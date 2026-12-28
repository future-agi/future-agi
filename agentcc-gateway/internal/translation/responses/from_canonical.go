package responses

import (
	"bytes"
	"encoding/json"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ResponseFromCanonical converts a canonical ChatCompletionResponse into an
// OpenAI Responses API response JSON body. It always mints a cryptographically
// random resp_<24hex> ID so responsesStore entries never collide across calls.
func (t *Translator) ResponseFromCanonical(resp *models.ChatCompletionResponse) ([]byte, error) {
	if resp == nil {
		resp = &models.ChatCompletionResponse{}
	}

	createdAt := resp.Created
	if createdAt == 0 {
		createdAt = time.Now().Unix()
	}

	status := "completed"
	var incomplete *responsesIncompleteDetails
	output := make([]any, 0, 2)

	if len(resp.Choices) > 0 {
		choice := resp.Choices[0]
		switch choice.FinishReason {
		case "length":
			status = "incomplete"
			incomplete = &responsesIncompleteDetails{Reason: "max_output_tokens"}
		case "content_filter":
			status = "incomplete"
			incomplete = &responsesIncompleteDetails{Reason: "content_filter"}
		}

		msg := choice.Message
		reasoningText := msg.ReasoningContent
		if reasoningText == "" {
			reasoningText = msg.Reasoning
		}
		if reasoningText != "" {
			output = append(output, responsesReasoningItem{
				ID:     randomID("rs_"),
				Type:   "reasoning",
				Status: "completed",
				Summary: []responsesSummaryPart{{
					Type: "summary_text",
					Text: reasoningText,
				}},
			})
		}

		text := extractCanonicalMessageText(msg.Content)
		hasRefusal := msg.Refusal != nil && *msg.Refusal != ""
		if text != "" || hasRefusal || len(msg.ToolCalls) == 0 {
			content := make([]any, 0, 2)
			if text != "" || (!hasRefusal && len(msg.ToolCalls) == 0) {
				content = append(content, responsesOutputTextPart{
					Type:        "output_text",
					Text:        text,
					Annotations: translateAnnotations(msg.Annotations),
				})
			}
			if hasRefusal {
				content = append(content, responsesRefusalPart{
					Type:    "refusal",
					Refusal: *msg.Refusal,
				})
			}
			output = append(output, responsesMessageItem{
				ID:      randomID("msg_"),
				Type:    "message",
				Status:  "completed",
				Role:    "assistant",
				Content: content,
			})
		}

		for _, tc := range msg.ToolCalls {
			callID := tc.ID
			if callID == "" {
				callID = models.NewToolCallID()
			}
			args := tc.Function.Arguments
			if strings.TrimSpace(args) == "" {
				args = "{}"
			}
			output = append(output, responsesFunctionCallItem{
				ID:        randomID("fc_"),
				Type:      "function_call",
				Status:    "completed",
				CallID:    callID,
				Name:      tc.Function.Name,
				Arguments: args,
			})
		}
	}

	out := responsesResponse{
		ID:                randomID("resp_"),
		Object:            "response",
		CreatedAt:         createdAt,
		Model:             resp.Model,
		Status:            status,
		IncompleteDetails: incomplete,
		Error:             nil,
		Output:            output,
		Usage:             translateUsage(resp.Usage),
		ParallelToolCalls: true,
		Tools:             []any{},
		ToolChoice:        "auto",
		Store:             true,
	}

	return json.Marshal(out)
}

func extractCanonicalMessageText(raw json.RawMessage) string {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return ""
	}
	var s string
	if json.Unmarshal(trimmed, &s) == nil {
		return s
	}
	var parts []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	}
	if json.Unmarshal(trimmed, &parts) == nil {
		var sb strings.Builder
		for _, p := range parts {
			if p.Text != "" {
				sb.WriteString(p.Text)
			}
		}
		return sb.String()
	}
	return ""
}

// translateAnnotations flattens Chat Completions-style nested url_citation
// annotations ({"type":"url_citation","url_citation":{...}}) into the flat
// Responses API annotation shape ({"type":"url_citation","url":...,"title":...,"start_index":...,"end_index":...}).
func translateAnnotations(raw json.RawMessage) json.RawMessage {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != '[' {
		return json.RawMessage(`[]`)
	}
	var items []json.RawMessage
	if err := json.Unmarshal(trimmed, &items); err != nil {
		return json.RawMessage(`[]`)
	}
	if len(items) == 0 {
		return json.RawMessage(`[]`)
	}
	out := make([]any, 0, len(items))
	for _, item := range items {
		var nested struct {
			Type        string `json:"type"`
			URLCitation *struct {
				StartIndex int    `json:"start_index"`
				EndIndex   int    `json:"end_index"`
				URL        string `json:"url"`
				Title      string `json:"title,omitempty"`
			} `json:"url_citation"`
		}
		if json.Unmarshal(item, &nested) == nil && nested.Type == "url_citation" && nested.URLCitation != nil {
			flat := map[string]any{
				"type":        "url_citation",
				"url":         nested.URLCitation.URL,
				"start_index": nested.URLCitation.StartIndex,
				"end_index":   nested.URLCitation.EndIndex,
			}
			if nested.URLCitation.Title != "" {
				flat["title"] = nested.URLCitation.Title
			}
			out = append(out, flat)
			continue
		}
		out = append(out, item)
	}
	b, err := json.Marshal(out)
	if err != nil {
		return json.RawMessage(`[]`)
	}
	return b
}

func translateUsage(u *models.Usage) *responsesUsage {
	if u == nil {
		return nil
	}
	uCopy := *u
	uCopy.ParseDetails()
	total := uCopy.TotalTokens
	if total == 0 && (uCopy.PromptTokens > 0 || uCopy.CompletionTokens > 0) {
		total = uCopy.PromptTokens + uCopy.CompletionTokens
	}
	return &responsesUsage{
		InputTokens: uCopy.PromptTokens,
		InputTokensDetails: responsesInputTokensDetails{
			CachedTokens: uCopy.PromptDetails.CachedTokens,
		},
		OutputTokens: uCopy.CompletionTokens,
		OutputTokensDetails: responsesOutputTokensDetail{
			ReasoningTokens: uCopy.CompletionDetails.ReasoningTokens,
		},
		TotalTokens: total,
	}
}
