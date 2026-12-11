package accountpool

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	// DefaultCodexResponsesURL is OpenAI's official ChatGPT Codex backend endpoint.
	DefaultCodexResponsesURL = "https://chatgpt.com/backend-api/codex/responses"
	codexOriginatorHeader    = "codex_cli_rs"
	codexOpenAIBetaHeader    = "responses=experimental"
)

// IsCodexOAuthAccount reports whether acct/creds represent an OpenAI Codex OAuth
// subscription account that should route through the ChatGPT Codex Responses backend.
func IsCodexOAuthAccount(acct *Account, creds CredentialMaterial) bool {
	if acct == nil || !IsOAuthAuthType(acct.AuthType) {
		return false
	}
	if strings.TrimSpace(acct.ChatGPTAccountID) != "" || strings.TrimSpace(creds.ChatGPTAccountID) != "" {
		return true
	}
	oauthProv := strings.ToLower(strings.TrimSpace(acct.OAuthProvider))
	if oauthProv == "openai-codex" || oauthProv == "openai-oidc" || oauthProv == "codex" || oauthProv == "chatgpt" {
		return true
	}
	prov := strings.ToLower(strings.TrimSpace(acct.Provider))
	return (prov == "openai" || prov == "codex" || prov == "openai-codex") && oauthProv == ""
}

// CodexResponsesRequest is the request payload sent to chatgpt.com/backend-api/codex/responses.
type CodexResponsesRequest struct {
	Model        string           `json:"model"`
	Instructions string           `json:"instructions"`
	Input        []map[string]any `json:"input"`
	Tools        []map[string]any `json:"tools,omitempty"`
	ToolChoice   json.RawMessage  `json:"tool_choice,omitempty"`
	Store        bool             `json:"store"`
	Stream       bool             `json:"stream"`
}

// CodexUpstreamProvider implements providers.Provider for OpenAI Codex OAuth accounts,
// translating standard OpenAI Chat Completions requests/responses/SSE streams to and from
// OpenAI's ChatGPT Codex Responses backend.
type CodexUpstreamProvider struct {
	endpointURL      string
	accessToken      string
	chatGPTAccountID string
	httpClient       *http.Client
}

// NewCodexUpstreamProvider constructs a CodexUpstreamProvider.
// baseURL may be empty (defaults to DefaultCodexResponsesURL) or overridden for tests.
func NewCodexUpstreamProvider(accessToken, chatGPTAccountID, baseURL string, httpClient *http.Client) *CodexUpstreamProvider {
	endpoint := strings.TrimSpace(baseURL)
	if endpoint == "" {
		endpoint = DefaultCodexResponsesURL
	} else {
		trimmed := strings.TrimRight(endpoint, "/")
		if !strings.HasSuffix(trimmed, "/responses") {
			endpoint = trimmed + "/responses"
		} else {
			endpoint = trimmed
		}
	}
	client := httpClient
	if client == nil {
		client = newSSRFSafeHTTPClient(120 * time.Second)
	}
	return &CodexUpstreamProvider{
		endpointURL:      endpoint,
		accessToken:      strings.TrimSpace(accessToken),
		chatGPTAccountID: strings.TrimSpace(chatGPTAccountID),
		httpClient:       client,
	}
}

// ID returns the provider identifier.
func (p *CodexUpstreamProvider) ID() string { return "openai-codex" }

// Close satisfies providers.Provider.
func (p *CodexUpstreamProvider) Close() error { return nil }

// ListModels returns the default Codex subscription models.
func (p *CodexUpstreamProvider) ListModels(_ context.Context) ([]models.ModelObject, error) {
	now := time.Now().Unix()
	list := DefaultCodexModels()
	out := make([]models.ModelObject, 0, len(list))
	for _, id := range list {
		out = append(out, models.ModelObject{
			ID:      id,
			Object:  "model",
			Created: now,
			OwnedBy: "openai-codex",
		})
	}
	return out, nil
}

// TranslateChatToCodexResponses converts a standard OpenAI ChatCompletionRequest
// into OpenAI's ChatGPT Codex Responses API payload.
func TranslateChatToCodexResponses(req *models.ChatCompletionRequest) (CodexResponsesRequest, error) {
	if req == nil {
		return CodexResponsesRequest{}, fmt.Errorf("%w: request is required", ErrInvalidInput)
	}
	model := strings.TrimSpace(req.Model)
	if prefix, suffix, ok := strings.Cut(model, "/"); ok && (strings.EqualFold(prefix, "openai") || strings.EqualFold(prefix, "openai-codex") || strings.EqualFold(prefix, "codex")) {
		model = suffix
	}
	if model == "" {
		model = "gpt-5.3-codex"
	}

	var sysParts []string
	input := make([]map[string]any, 0, len(req.Messages))

	for _, msg := range req.Messages {
		role := strings.ToLower(strings.TrimSpace(msg.Role))
		text := extractMessagePlainText(msg.Content)
		switch role {
		case "system", "developer":
			if text != "" {
				sysParts = append(sysParts, text)
			}
		case "user":
			input = append(input, map[string]any{
				"type": "message",
				"role": "user",
				"content": []map[string]any{
					{"type": "input_text", "text": text},
				},
			})
		case "assistant":
			if text != "" {
				input = append(input, map[string]any{
					"type": "message",
					"role": "assistant",
					"content": []map[string]any{
						{"type": "output_text", "text": text},
					},
				})
			}
			for _, tc := range msg.ToolCalls {
				callID := tc.ID
				if callID == "" {
					callID = models.NewToolCallID()
				}
				input = append(input, map[string]any{
					"type":      "function_call",
					"call_id":   callID,
					"name":      tc.Function.Name,
					"arguments": tc.Function.Arguments,
				})
			}
		case "tool":
			input = append(input, map[string]any{
				"type":    "function_call_output",
				"call_id": msg.ToolCallID,
				"output":  text,
			})
		default:
			if text != "" {
				input = append(input, map[string]any{
					"type": "message",
					"role": "user",
					"content": []map[string]any{
						{"type": "input_text", "text": text},
					},
				})
			}
		}
	}

	instructions := strings.Join(sysParts, "\n\n")
	if strings.TrimSpace(instructions) == "" {
		instructions = "You are a helpful assistant."
	}

	var tools []map[string]any
	for _, t := range req.Tools {
		if t.Function.Name == "" {
			continue
		}
		entry := map[string]any{
			"type": "function",
			"name": t.Function.Name,
		}
		if t.Function.Description != "" {
			entry["description"] = t.Function.Description
		}
		if len(t.Function.Parameters) > 0 {
			entry["parameters"] = t.Function.Parameters
		}
		tools = append(tools, entry)
	}

	return CodexResponsesRequest{
		Model:        model,
		Instructions: instructions,
		Input:        input,
		Tools:        tools,
		ToolChoice:   req.ToolChoice,
		Store:        false,
		Stream:       true,
	}, nil
}

func (p *CodexUpstreamProvider) doRequest(ctx context.Context, req *models.ChatCompletionRequest) (*http.Response, string, error) {
	if !isAllowedCodexEndpoint(p.endpointURL) {
		return nil, "", &models.APIError{
			Status:  http.StatusBadGateway,
			Code:    "codex_unsafe_endpoint",
			Message: "Codex upstream endpoint must be pinned to the official https://chatgpt.com host",
		}
	}
	payload, err := TranslateChatToCodexResponses(req)
	if err != nil {
		return nil, "", err
	}
	bodyBytes, err := json.Marshal(payload)
	if err != nil {
		return nil, "", err
	}
	httpReq, err := http.NewRequestWithContext(ctx, http.MethodPost, p.endpointURL, bytes.NewReader(bodyBytes))
	if err != nil {
		return nil, "", err
	}
	httpReq.Header.Set("Authorization", "Bearer "+p.accessToken)
	if p.chatGPTAccountID != "" {
		httpReq.Header.Set("ChatGPT-Account-Id", p.chatGPTAccountID)
	}
	httpReq.Header.Set("OpenAI-Beta", codexOpenAIBetaHeader)
	httpReq.Header.Set("originator", codexOriginatorHeader)
	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("Accept", "text/event-stream")

	resp, err := p.httpClient.Do(httpReq)
	if err != nil {
		return nil, payload.Model, &models.APIError{
			Status:  http.StatusBadGateway,
			Code:    "codex_upstream_unreachable",
			Message: "Failed to reach OpenAI Codex upstream",
		}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		defer resp.Body.Close()
		_, _ = io.ReadAll(io.LimitReader(resp.Body, 4096))
		return nil, payload.Model, &models.APIError{
			Status:         resp.StatusCode,
			UpstreamStatus: resp.StatusCode,
			Code:           "codex_upstream_error",
			Message:        fmt.Sprintf("OpenAI Codex upstream returned HTTP %d", resp.StatusCode),
		}
	}
	return resp, payload.Model, nil
}

// ChatCompletion executes a non-streaming OpenAI ChatCompletionRequest against the
// Codex Responses SSE endpoint and aggregates the response into standard OpenAI JSON.
func (p *CodexUpstreamProvider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	resp, model, err := p.doRequest(ctx, req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	var (
		respID       = "chatcmpl-codex"
		respModel    = model
		textBuf      strings.Builder
		toolOrder    []string
		toolByKey    = make(map[string]*models.ToolCall)
		usage        *models.Usage
		finishReason = "stop"
	)

	scanner := bufio.NewScanner(resp.Body)
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if !strings.HasPrefix(line, "data:") {
			continue
		}
		data := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
		if data == "" || data == "[DONE]" {
			continue
		}
		var ev codexSSEEvent
		if json.Unmarshal([]byte(data), &ev) != nil {
			continue
		}
		switch ev.Type {
		case "response.created":
			if ev.Response != nil {
				if ev.Response.ID != "" {
					respID = ev.Response.ID
				}
				if ev.Response.Model != "" {
					respModel = ev.Response.Model
				}
			}
		case "response.output_text.delta":
			textBuf.WriteString(ev.Delta)
		case "response.output_item.added":
			if ev.Item != nil && ev.Item.Type == "function_call" {
				key := ev.Item.ID
				if key == "" {
					key = ev.Item.CallID
				}
				if key == "" {
					key = models.NewToolCallID()
				}
				callID := ev.Item.CallID
				if callID == "" {
					callID = key
				}
				if _, exists := toolByKey[key]; !exists {
					toolOrder = append(toolOrder, key)
					toolByKey[key] = &models.ToolCall{
						ID:   callID,
						Type: "function",
						Function: models.FunctionCall{
							Name:      ev.Item.Name,
							Arguments: ev.Item.Arguments,
						},
					}
				}
			}
		case "response.function_call_arguments.delta":
			if tc, ok := toolByKey[ev.ItemID]; ok {
				tc.Function.Arguments += ev.Delta
			}
		case "response.output_item.done":
			if ev.Item != nil && ev.Item.Type == "function_call" {
				key := ev.Item.ID
				if key == "" {
					key = ev.Item.CallID
				}
				if tc, ok := toolByKey[key]; ok {
					if ev.Item.Name != "" {
						tc.Function.Name = ev.Item.Name
					}
					if ev.Item.Arguments != "" {
						tc.Function.Arguments = ev.Item.Arguments
					}
				}
			}
		case "response.completed":
			if ev.Response != nil {
				if ev.Response.ID != "" {
					respID = ev.Response.ID
				}
				if ev.Response.Model != "" {
					respModel = ev.Response.Model
				}
				if ev.Response.Usage != nil {
					usage = codexUsageToModelUsage(ev.Response.Usage)
				}
			}
		case "response.failed", "error":
			return nil, sanitizeCodexStreamError(ev.Error)
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, err
	}

	toolCalls := make([]models.ToolCall, 0, len(toolOrder))
	for _, k := range toolOrder {
		if tc := toolByKey[k]; tc != nil {
			toolCalls = append(toolCalls, *tc)
		}
	}
	if len(toolCalls) > 0 {
		finishReason = "tool_calls"
	}

	var contentRaw json.RawMessage
	if textBuf.Len() > 0 || len(toolCalls) == 0 {
		contentRaw, _ = json.Marshal(textBuf.String())
	}
	return &models.ChatCompletionResponse{
		ID:      respID,
		Object:  "chat.completion",
		Created: time.Now().Unix(),
		Model:   respModel,
		Choices: []models.Choice{
			{
				Index: 0,
				Message: models.Message{
					Role:      "assistant",
					Content:   contentRaw,
					ToolCalls: toolCalls,
				},
				FinishReason: finishReason,
			},
		},
		Usage: usage,
	}, nil
}

// StreamChatCompletion streams normalized OpenAI Chat Completions chunks from the Codex Responses SSE backend.
func (p *CodexUpstreamProvider) StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	chunks := make(chan models.StreamChunk, 32)
	errCh := make(chan error, 1)

	go func() {
		defer close(chunks)
		defer close(errCh)

		resp, model, err := p.doRequest(ctx, req)
		if err != nil {
			select {
			case errCh <- err:
			case <-ctx.Done():
			}
			return
		}
		defer resp.Body.Close()

		sendChunk := func(chunk models.StreamChunk) bool {
			select {
			case chunks <- chunk:
				return true
			case <-ctx.Done():
				return false
			}
		}
		sendErr := func(err error) {
			select {
			case errCh <- err:
			case <-ctx.Done():
			}
		}

		respID := "chatcmpl-codex"
		respModel := model
		created := time.Now().Unix()
		sentRole := false
		toolIdxByKey := make(map[string]int)
		toolArgsSeen := make(map[string]bool)
		nextToolIdx := 0

		scanner := bufio.NewScanner(resp.Body)
		scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
		for scanner.Scan() {
			if ctx.Err() != nil {
				sendErr(ctx.Err())
				return
			}
			line := strings.TrimSpace(scanner.Text())
			if !strings.HasPrefix(line, "data:") {
				continue
			}
			data := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
			if data == "" || data == "[DONE]" {
				continue
			}
			var ev codexSSEEvent
			if json.Unmarshal([]byte(data), &ev) != nil {
				continue
			}
			switch ev.Type {
			case "response.created":
				if ev.Response != nil {
					if ev.Response.ID != "" {
						respID = ev.Response.ID
					}
					if ev.Response.Model != "" {
						respModel = ev.Response.Model
					}
				}
			case "response.output_text.delta":
				if ev.Delta == "" {
					continue
				}
				deltaText := ev.Delta
				d := models.Delta{Content: &deltaText}
				if !sentRole {
					d.Role = "assistant"
					sentRole = true
				}
				if !sendChunk(models.StreamChunk{
					ID:      respID,
					Object:  "chat.completion.chunk",
					Created: created,
					Model:   respModel,
					Choices: []models.StreamChoice{{Index: 0, Delta: d}},
				}) {
					return
				}
			case "response.output_item.added":
				if ev.Item != nil && ev.Item.Type == "function_call" {
					key := ev.Item.ID
					if key == "" {
						key = ev.Item.CallID
					}
					callID := ev.Item.CallID
					if callID == "" {
						callID = key
					}
					idx := nextToolIdx
					nextToolIdx++
					toolIdxByKey[key] = idx
					d := models.Delta{
						ToolCalls: []models.ToolCallDelta{
							{
								Index: idx,
								ID:    callID,
								Type:  "function",
								Function: &models.FunctionCallDelta{
									Name:      ev.Item.Name,
									Arguments: "",
								},
							},
						},
					}
					if !sentRole {
						d.Role = "assistant"
						sentRole = true
					}
					if !sendChunk(models.StreamChunk{
						ID:      respID,
						Object:  "chat.completion.chunk",
						Created: created,
						Model:   respModel,
						Choices: []models.StreamChoice{{Index: 0, Delta: d}},
					}) {
						return
					}
				}
			case "response.function_call_arguments.delta":
				idx, ok := toolIdxByKey[ev.ItemID]
				if !ok {
					continue
				}
				if ev.Delta != "" {
					toolArgsSeen[ev.ItemID] = true
				}
				if !sendChunk(models.StreamChunk{
					ID:      respID,
					Object:  "chat.completion.chunk",
					Created: created,
					Model:   respModel,
					Choices: []models.StreamChoice{
						{
							Index: 0,
							Delta: models.Delta{
								ToolCalls: []models.ToolCallDelta{
									{
										Index: idx,
										Function: &models.FunctionCallDelta{
											Arguments: ev.Delta,
										},
									},
								},
							},
						},
					},
				}) {
					return
				}
			case "response.output_item.done":
				if ev.Item != nil && ev.Item.Type == "function_call" && ev.Item.Arguments != "" {
					key := ev.Item.ID
					if key == "" {
						key = ev.Item.CallID
					}
					callID := ev.Item.CallID
					if callID == "" {
						callID = key
					}
					idx, exists := toolIdxByKey[key]
					if !exists {
						idx = nextToolIdx
						nextToolIdx++
						toolIdxByKey[key] = idx
						d := models.Delta{
							ToolCalls: []models.ToolCallDelta{
								{
									Index: idx,
									ID:    callID,
									Type:  "function",
									Function: &models.FunctionCallDelta{
										Name:      ev.Item.Name,
										Arguments: ev.Item.Arguments,
									},
								},
							},
						}
						if !sentRole {
							d.Role = "assistant"
							sentRole = true
						}
						toolArgsSeen[key] = true
						if !sendChunk(models.StreamChunk{
							ID:      respID,
							Object:  "chat.completion.chunk",
							Created: created,
							Model:   respModel,
							Choices: []models.StreamChoice{{Index: 0, Delta: d}},
						}) {
							return
						}
					} else if !toolArgsSeen[key] {
						toolArgsSeen[key] = true
						if !sendChunk(models.StreamChunk{
							ID:      respID,
							Object:  "chat.completion.chunk",
							Created: created,
							Model:   respModel,
							Choices: []models.StreamChoice{
								{
									Index: 0,
									Delta: models.Delta{
										ToolCalls: []models.ToolCallDelta{
											{
												Index: idx,
												Function: &models.FunctionCallDelta{
													Arguments: ev.Item.Arguments,
												},
											},
										},
									},
								},
							},
						}) {
							return
						}
					}
				}
			case "response.completed":
				finish := "stop"
				if nextToolIdx > 0 {
					finish = "tool_calls"
				}
				var usage *models.Usage
				if ev.Response != nil {
					if ev.Response.ID != "" {
						respID = ev.Response.ID
					}
					if ev.Response.Model != "" {
						respModel = ev.Response.Model
					}
					if ev.Response.Usage != nil {
						usage = codexUsageToModelUsage(ev.Response.Usage)
					}
				}
				if !sendChunk(models.StreamChunk{
					ID:      respID,
					Object:  "chat.completion.chunk",
					Created: created,
					Model:   respModel,
					Choices: []models.StreamChoice{{Index: 0, Delta: models.Delta{}, FinishReason: &finish}},
					Usage:   usage,
				}) {
					return
				}
			case "response.failed", "error":
				sendErr(sanitizeCodexStreamError(ev.Error))
				return
			}
		}
		if err := scanner.Err(); err != nil && ctx.Err() == nil {
			sendErr(err)
		}
	}()

	return chunks, errCh
}

type codexSSEError struct {
	Code    string `json:"code,omitempty"`
	Type    string `json:"type,omitempty"`
	Message string `json:"message,omitempty"`
}

// sanitizeCodexStreamError maps upstream Codex SSE error payloads to safe,
// generic error codes and fixed messages. Raw upstream error text is NEVER
// echoed to callers because it can expose a shared account owner's email,
// ChatGPT account ID, subscription/billing details, or credential fragments (F7).
func sanitizeCodexStreamError(evErr *codexSSEError) *models.APIError {
	if evErr == nil {
		return &models.APIError{
			Status:  http.StatusBadGateway,
			Code:    "codex_stream_error",
			Message: "OpenAI Codex upstream stream failed",
		}
	}
	code := strings.ToLower(strings.TrimSpace(evErr.Code))
	errType := strings.ToLower(strings.TrimSpace(evErr.Type))
	msgLower := strings.ToLower(strings.TrimSpace(evErr.Message))

	switch {
	case code == "rate_limit_exceeded" || code == "too_many_requests" || errType == "rate_limit_error" || strings.Contains(msgLower, "rate limit"):
		return &models.APIError{
			Status:         http.StatusTooManyRequests,
			UpstreamStatus: http.StatusTooManyRequests,
			Type:           models.ErrTypeRateLimit,
			Code:           "codex_rate_limited",
			Message:        "OpenAI Codex upstream is currently rate-limited",
		}
	case code == "insufficient_quota" || code == "quota_exceeded" || code == "usage_limit_reached" || strings.Contains(msgLower, "usage limit") || strings.Contains(msgLower, "quota"):
		return &models.APIError{
			Status:         http.StatusTooManyRequests,
			UpstreamStatus: http.StatusTooManyRequests,
			Type:           models.ErrTypeRateLimit,
			Code:           "codex_quota_exceeded",
			Message:        "OpenAI Codex upstream quota exceeded",
		}
	case code == "invalid_api_key" || code == "token_expired" || code == "unauthorized" || errType == "authentication_error":
		return &models.APIError{
			Status:         http.StatusBadGateway,
			UpstreamStatus: http.StatusUnauthorized,
			Code:           "codex_auth_error",
			Message:        "OpenAI Codex upstream authentication failed",
		}
	case code == "model_not_found" || code == "context_length_exceeded" || errType == "invalid_request_error":
		return &models.APIError{
			Status:         http.StatusBadRequest,
			UpstreamStatus: http.StatusBadRequest,
			Type:           models.ErrTypeInvalidRequest,
			Code:           "codex_invalid_request",
			Message:        "OpenAI Codex upstream rejected the request",
		}
	default:
		return &models.APIError{
			Status:  http.StatusBadGateway,
			Code:    "codex_stream_error",
			Message: "OpenAI Codex upstream stream failed",
		}
	}
}

type codexSSEEvent struct {
	Type     string             `json:"type"`
	Delta    string             `json:"delta,omitempty"`
	ItemID   string             `json:"item_id,omitempty"`
	Item     *codexOutputItem   `json:"item,omitempty"`
	Response *codexResponseBody `json:"response,omitempty"`
	Error    *codexSSEError     `json:"error,omitempty"`
}

type codexOutputItem struct {
	ID        string `json:"id"`
	Type      string `json:"type"`
	CallID    string `json:"call_id,omitempty"`
	Name      string `json:"name,omitempty"`
	Arguments string `json:"arguments,omitempty"`
}

type codexResponseBody struct {
	ID    string      `json:"id"`
	Model string      `json:"model"`
	Usage *codexUsage `json:"usage,omitempty"`
}

type codexUsage struct {
	InputTokens        int `json:"input_tokens"`
	OutputTokens       int `json:"output_tokens"`
	TotalTokens        int `json:"total_tokens"`
	InputTokensDetails *struct {
		CachedTokens int `json:"cached_tokens"`
	} `json:"input_tokens_details,omitempty"`
}

func codexUsageToModelUsage(u *codexUsage) *models.Usage {
	if u == nil {
		return nil
	}
	total := u.TotalTokens
	if total == 0 {
		total = u.InputTokens + u.OutputTokens
	}
	out := &models.Usage{
		PromptTokens:     u.InputTokens,
		CompletionTokens: u.OutputTokens,
		TotalTokens:      total,
	}
	if u.InputTokensDetails != nil && u.InputTokensDetails.CachedTokens > 0 {
		out.PromptDetails.CachedTokens = u.InputTokensDetails.CachedTokens
		out.MergeDetails()
	}
	return out
}

func extractMessagePlainText(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return s
	}
	var parts []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	}
	if json.Unmarshal(raw, &parts) == nil {
		var b strings.Builder
		for _, part := range parts {
			if part.Text != "" {
				b.WriteString(part.Text)
			}
		}
		return b.String()
	}
	return ""
}
