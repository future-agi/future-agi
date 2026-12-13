package anthropicfmt

import (
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ExtractMinimalRequest extracts model, stream flag, and max_tokens presence from an Anthropic request body.
func ExtractMinimalRequest(reqBody []byte) (model string, stream bool, hasMaxTokens bool, err error) {
	var m struct {
		Model     string           `json:"model"`
		Stream    bool             `json:"stream"`
		MaxTokens *json.RawMessage `json:"max_tokens"`
	}
	if err := json.Unmarshal(reqBody, &m); err != nil {
		return "", false, false, err
	}
	return m.Model, m.Stream, m.MaxTokens != nil, nil
}

// ExtractTextFromMessages extracts text content from an Anthropic messages request for guardrail inspection.
func ExtractTextFromMessages(reqBody []byte) string {
	var m struct {
		System   json.RawMessage `json:"system"`
		Messages []struct {
			Role    string          `json:"role"`
			Content json.RawMessage `json:"content"`
		} `json:"messages"`
	}
	if err := json.Unmarshal(reqBody, &m); err != nil {
		return ""
	}

	var parts []string

	// Extract system text.
	if m.System != nil {
		parts = append(parts, extractAnthropicContent(m.System)...)
	}

	// Extract message text.
	for _, msg := range m.Messages {
		if msg.Content != nil {
			parts = append(parts, extractAnthropicContent(msg.Content)...)
		}
	}

	return joinParts(parts)
}

// ExtractTextFromResponse extracts text from an Anthropic messages response.
func ExtractTextFromResponse(respBody []byte) string {
	var m struct {
		Content []struct {
			Type string `json:"type"`
			Text string `json:"text"`
		} `json:"content"`
	}
	if err := json.Unmarshal(respBody, &m); err != nil {
		return ""
	}
	var parts []string
	for _, c := range m.Content {
		if c.Type == "text" && c.Text != "" {
			parts = append(parts, c.Text)
		}
	}
	return joinParts(parts)
}

// Usage holds the disjoint token counts of an Anthropic Messages response.
// CacheCreation breaks down writes already included in CacheCreationInputTokens.
type Usage struct {
	InputTokens              int                     `json:"input_tokens"`
	OutputTokens             int                     `json:"output_tokens"`
	CacheReadInputTokens     int                     `json:"cache_read_input_tokens,omitempty"`
	CacheCreationInputTokens int                     `json:"cache_creation_input_tokens,omitempty"`
	CacheCreation            *models.CacheCreation   `json:"cache_creation,omitempty"`
	ServerToolUse            *models.ServerToolUsage `json:"server_tool_use,omitempty"`
}

func (u Usage) Canonical() *models.Usage {
	if u.ServerToolUse != nil && u.ServerToolUse.WebSearchRequests == 0 {
		u.ServerToolUse = nil
	}
	prompt := u.InputTokens + u.CacheReadInputTokens + u.CacheCreationInputTokens
	return &models.Usage{
		PromptTokens:             prompt,
		CompletionTokens:         u.OutputTokens,
		TotalTokens:              prompt + u.OutputTokens,
		PromptTokensDetails:      models.CachedTokensDetails(u.CacheReadInputTokens),
		CacheCreationInputTokens: u.CacheCreationInputTokens,
		CacheCreation:            u.CacheCreation,
		ServerToolUse:            u.ServerToolUse,
	}
}

func ExtractUsage(respBody []byte) *models.Usage {
	var m struct {
		Usage Usage `json:"usage"`
	}
	if json.Unmarshal(respBody, &m) != nil {
		return &models.Usage{}
	}
	return m.Usage.Canonical()
}

// ExtractModel extracts the model name from an Anthropic response body.
func ExtractModel(respBody []byte) string {
	var m struct {
		Model string `json:"model"`
	}
	if err := json.Unmarshal(respBody, &m); err != nil {
		return ""
	}
	return m.Model
}

// extractAnthropicContent handles content that can be a string or array of content blocks.
func extractAnthropicContent(raw json.RawMessage) []string {
	// Try as string first.
	var s string
	if err := json.Unmarshal(raw, &s); err == nil && s != "" {
		return []string{s}
	}

	// Try as array of content blocks.
	var blocks []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	}
	if err := json.Unmarshal(raw, &blocks); err == nil {
		var parts []string
		for _, b := range blocks {
			if b.Type == "text" && b.Text != "" {
				parts = append(parts, b.Text)
			}
		}
		return parts
	}

	return nil
}

func joinParts(parts []string) string {
	if len(parts) == 0 {
		return ""
	}
	result := parts[0]
	for _, p := range parts[1:] {
		result += " " + p
	}
	return result
}
