package accountpool

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"slices"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

const (
	codexOriginatorHeader = "codex_cli_rs"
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

// CodexTextFormat is the Responses API text.format object (the equivalent of
// Chat Completions response_format).
type CodexTextFormat struct {
	Type   string          `json:"type"`
	Name   string          `json:"name,omitempty"`
	Schema json.RawMessage `json:"schema,omitempty"`
	Strict *bool           `json:"strict,omitempty"`
}

// CodexTextConfig is the Responses API text object.
type CodexTextConfig struct {
	Format *CodexTextFormat `json:"format,omitempty"`
}

// CodexReasoningConfig is the Responses API reasoning object.
type CodexReasoningConfig struct {
	Effort string `json:"effort,omitempty"`
}

// CodexResponsesRequest is the request payload sent to chatgpt.com/backend-api/codex/responses.
//
// There is no temperature field: the ChatGPT Codex backend does not accept
// one, so TranslateChatToCodexResponses refuses a non-default temperature
// instead of dropping it.
type CodexResponsesRequest struct {
	Model           string                `json:"model"`
	Instructions    string                `json:"instructions"`
	Input           []map[string]any      `json:"input"`
	Tools           []map[string]any      `json:"tools,omitempty"`
	ToolChoice      json.RawMessage       `json:"tool_choice,omitempty"`
	MaxOutputTokens *int                  `json:"max_output_tokens,omitempty"`
	Text            *CodexTextConfig      `json:"text,omitempty"`
	Reasoning       *CodexReasoningConfig `json:"reasoning,omitempty"`
	Store           bool                  `json:"store"`
	Stream          bool                  `json:"stream"`
}

// codexMinOutputTokens is the smallest max_output_tokens the ChatGPT Codex
// backend accepts; smaller limits are raised to it rather than refused.
const codexMinOutputTokens = 16

// codexUnsupported builds the 400 returned for a Chat Completions feature that
// cannot be sent to a Codex subscription account.
func codexUnsupported(code, param, what string) *models.APIError {
	apiErr := &models.APIError{
		Status:  http.StatusBadRequest,
		Type:    "invalid_request_error",
		Code:    code,
		Message: what + " is not supported for Codex subscription accounts",
	}
	if param != "" {
		p := param
		apiErr.Param = &p
	}
	return apiErr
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
	list := codexFallbackModels()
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
		return CodexResponsesRequest{}, &models.APIError{
			Status:  http.StatusBadRequest,
			Type:    "invalid_request_error",
			Code:    "invalid_request",
			Message: "request is required",
		}
	}
	model := strings.TrimSpace(req.Model)
	if prefix, suffix, ok := strings.Cut(model, "/"); ok && (strings.EqualFold(prefix, "openai") || strings.EqualFold(prefix, "openai-codex") || strings.EqualFold(prefix, "codex")) {
		model = strings.TrimSpace(suffix)
	}
	if model == "" {
		return CodexResponsesRequest{}, &models.APIError{
			Status:  http.StatusBadRequest,
			Type:    "invalid_request_error",
			Code:    "missing_model",
			Message: "model is required for Codex requests",
		}
	}
	if req.Audio != nil {
		return CodexResponsesRequest{}, codexUnsupported("unsupported_parameter", "audio", "audio output")
	}
	for _, m := range req.Modalities {
		if strings.EqualFold(strings.TrimSpace(m), "audio") {
			return CodexResponsesRequest{}, codexUnsupported("unsupported_parameter", "modalities", "modalities=audio")
		}
	}
	if lacks := lackedTool(req); lacks != nil {
		return CodexResponsesRequest{}, lacks
	}
	// 1 is the backend's own default, so dropping it changes nothing.
	if req.Temperature != nil && *req.Temperature != 1 {
		return CodexResponsesRequest{}, codexUnsupported("unsupported_parameter", "temperature", "temperature")
	}

	var sysParts []string
	input := make([]map[string]any, 0, len(req.Messages))

	for i, msg := range models.NormalizeLegacyFunctionCalls(req.Messages) {
		role := strings.ToLower(strings.TrimSpace(msg.Role))
		if role != "user" && role != "" && contentHasAudioPart(msg.Content) {
			return CodexResponsesRequest{}, codexUnsupported("unsupported_content_part", fmt.Sprintf("messages[%d].content", i), "audio input (input_audio)")
		}
		switch role {
		case "system", "developer":
			text := extractMessagePlainText(msg.Content)
			if text != "" {
				sysParts = append(sysParts, text)
			}
		case "user":
			parts, err := translateUserContentToCodex(msg.Content)
			if err != nil {
				return CodexResponsesRequest{}, err
			}
			input = append(input, map[string]any{
				"type":    "message",
				"role":    "user",
				"content": parts,
			})
		case "assistant":
			text := extractMessagePlainText(msg.Content)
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
				"output":  extractMessagePlainText(msg.Content),
			})
		default:
			parts, err := translateUserContentToCodex(msg.Content)
			if err != nil {
				return CodexResponsesRequest{}, err
			}
			if len(parts) > 0 {
				input = append(input, map[string]any{
					"type":    "message",
					"role":    "user",
					"content": parts,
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

	var maxOut *int
	if req.MaxCompletionTokens != nil && *req.MaxCompletionTokens > 0 {
		v := *req.MaxCompletionTokens
		maxOut = &v
	} else if req.MaxTokens != nil && *req.MaxTokens > 0 {
		v := *req.MaxTokens
		maxOut = &v
	}
	if maxOut != nil && *maxOut < codexMinOutputTokens {
		v := codexMinOutputTokens
		maxOut = &v
	}

	var textCfg *CodexTextConfig
	if req.ResponseFormat != nil && strings.TrimSpace(req.ResponseFormat.Type) != "" {
		fmtCfg, err := translateResponseFormatToCodex(req.ResponseFormat)
		if err != nil {
			return CodexResponsesRequest{}, err
		}
		textCfg = &CodexTextConfig{Format: fmtCfg}
	}

	var reasoningCfg *CodexReasoningConfig
	if effort := extractReasoningEffort(req.Extra); effort != "" {
		reasoningCfg = &CodexReasoningConfig{Effort: effort}
	}

	return CodexResponsesRequest{
		Model:           model,
		Instructions:    instructions,
		Input:           input,
		Tools:           tools,
		ToolChoice:      req.ToolChoice,
		MaxOutputTokens: maxOut,
		Text:            textCfg,
		Reasoning:       reasoningCfg,
		Store:           false,
		Stream:          true,
	}, nil
}

func translateUserContentToCodex(raw json.RawMessage) ([]map[string]any, error) {
	if len(raw) == 0 {
		return []map[string]any{{"type": "input_text", "text": ""}}, nil
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return []map[string]any{{"type": "input_text", "text": s}}, nil
	}
	var parts []struct {
		Type     string          `json:"type"`
		Text     string          `json:"text"`
		ImageURL json.RawMessage `json:"image_url,omitempty"`
		Detail   string          `json:"detail,omitempty"`
	}
	if err := json.Unmarshal(raw, &parts); err != nil {
		return []map[string]any{{"type": "input_text", "text": extractMessagePlainText(raw)}}, nil
	}
	out := make([]map[string]any, 0, len(parts))
	for _, part := range parts {
		typeName := strings.ToLower(strings.TrimSpace(part.Type))
		switch typeName {
		case "text", "input_text", "":
			out = append(out, map[string]any{
				"type": "input_text",
				"text": part.Text,
			})
		case "image_url", "input_image":
			url, detail := parseCodexImageURL(part.ImageURL)
			if url == "" {
				return nil, &models.APIError{
					Status:  http.StatusBadRequest,
					Type:    "invalid_request_error",
					Code:    "invalid_image_url",
					Message: "image_url part is missing url",
				}
			}
			if detail == "" {
				detail = strings.TrimSpace(part.Detail)
			}
			item := map[string]any{
				"type":      "input_image",
				"image_url": url,
			}
			if detail != "" {
				item["detail"] = detail
			}
			out = append(out, item)
		default:
			return nil, codexUnsupported("unsupported_content_part", "", fmt.Sprintf("content part type %q", part.Type))
		}
	}
	if len(out) == 0 {
		out = append(out, map[string]any{"type": "input_text", "text": ""})
	}
	return out, nil
}

func translateResponseFormatToCodex(rf *models.ResponseFormat) (*CodexTextFormat, error) {
	t := strings.ToLower(strings.TrimSpace(rf.Type))
	switch t {
	case "text", "json_object":
		return &CodexTextFormat{Type: t}, nil
	case "json_schema":
		var js struct {
			Name   string          `json:"name"`
			Schema json.RawMessage `json:"schema"`
			Strict *bool           `json:"strict,omitempty"`
		}
		if len(rf.JSONSchema) > 0 {
			if err := json.Unmarshal(rf.JSONSchema, &js); err != nil {
				return nil, &models.APIError{
					Status:  http.StatusBadRequest,
					Type:    "invalid_request_error",
					Code:    "invalid_response_format",
					Message: "invalid response_format.json_schema payload",
				}
			}
		}
		if len(bytes.TrimSpace(js.Schema)) == 0 {
			return nil, &models.APIError{
				Status:  http.StatusBadRequest,
				Type:    "invalid_request_error",
				Code:    "invalid_response_format",
				Message: "response_format.json_schema.schema is required",
			}
		}
		return &CodexTextFormat{
			Type:   "json_schema",
			Name:   js.Name,
			Schema: js.Schema,
			Strict: js.Strict,
		}, nil
	default:
		return nil, codexUnsupported("unsupported_response_format", "response_format", fmt.Sprintf("response_format.type %q", rf.Type))
	}
}

// parseCodexImageURL reads a Chat Completions image_url value, which is
// either {"url": ..., "detail": ...} or a bare URL string.
func parseCodexImageURL(raw json.RawMessage) (url, detail string) {
	if len(raw) == 0 {
		return "", ""
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return strings.TrimSpace(s), ""
	}
	var obj struct {
		URL    string `json:"url"`
		Detail string `json:"detail"`
	}
	if json.Unmarshal(raw, &obj) != nil {
		return "", ""
	}
	return strings.TrimSpace(obj.URL), strings.TrimSpace(obj.Detail)
}

// contentHasAudioPart reports whether a message's content array holds an
// audio part. Non-user messages are sent as plain text, so without this check
// an audio part there would be dropped without notice.
func contentHasAudioPart(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != '[' {
		return false
	}
	var parts []struct {
		Type string `json:"type"`
	}
	if json.Unmarshal(raw, &parts) != nil {
		return false
	}
	for _, part := range parts {
		switch strings.ToLower(strings.TrimSpace(part.Type)) {
		case "input_audio", "audio":
			return true
		}
	}
	return false
}

func extractReasoningEffort(extra map[string]json.RawMessage) string {
	if len(extra) == 0 {
		return ""
	}
	if raw, ok := extra["reasoning_effort"]; ok && len(raw) > 0 {
		var effort string
		if json.Unmarshal(raw, &effort) == nil && strings.TrimSpace(effort) != "" {
			return strings.TrimSpace(effort)
		}
	}
	if raw, ok := extra["reasoning"]; ok && len(raw) > 0 {
		var obj struct {
			Effort string `json:"effort"`
		}
		if json.Unmarshal(raw, &obj) == nil && strings.TrimSpace(obj.Effort) != "" {
			return strings.TrimSpace(obj.Effort)
		}
	}
	return ""
}

// LackedTool is the refusal of a request with a call of a custom tool in its history, for
// which an account has no form.
func (p *CodexUpstreamProvider) LackedTool(req *models.ChatCompletionRequest) error {
	if lacks := lackedTool(req); lacks != nil {
		return lacks
	}
	return nil
}

func lackedTool(req *models.ChatCompletionRequest) *models.APIError {
	for i, m := range req.Messages {
		if slices.ContainsFunc(m.ToolCalls, models.ToolCall.IsCustom) {
			lacks := models.ErrProviderLacksTool("unsupported_tool", "a call of a custom tool is not supported for Codex subscription accounts")
			param := fmt.Sprintf("messages[%d].tool_calls", i)
			lacks.Param = &param
			return lacks
		}
	}
	return nil
}

// ChatRouteDrops names what the translation leaves out, for the answer's
// x-agentcc-translation-drops header and the log.
func (p *CodexUpstreamProvider) ChatRouteDrops(req *models.ChatCompletionRequest) (models.ChatRoute, []string) {
	return models.RouteAccount, models.OmittedParams(models.RouteAccount, req)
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

	resp, err := common.DoStream(p.httpClient, httpReq)
	if err != nil {
		return nil, payload.Model, &models.APIError{
			Status:  http.StatusBadGateway,
			Code:    "codex_upstream_unreachable",
			Message: "Failed to reach OpenAI Codex upstream",
		}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		defer resp.Body.Close()
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		code := "codex_upstream_error"
		if resp.StatusCode == http.StatusTooManyRequests && codexPlanUsedUp(body, resp.Header) {
			code = "codex_quota_exceeded"
		}
		return nil, payload.Model, &models.APIError{
			Status:         resp.StatusCode,
			UpstreamStatus: resp.StatusCode,
			Code:           code,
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
		finishReason string
		incomplete   string
		ended        bool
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
		if err := answer.Check(data); err != nil {
			return nil, common.ReadError(err, 0, "codex upstream")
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
		case "response.completed", "response.incomplete":
			ended = true
			if ev.Type == "response.incomplete" {
				incomplete = codexIncompleteFinishReason(ev.Response)
			}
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
	switch {
	case incomplete != "":
		finishReason = incomplete
	case !ended:
		finishReason = ""
	case len(toolCalls) > 0:
		finishReason = "tool_calls"
	default:
		finishReason = "stop"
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

		answered := false // a part of the answer went out
		sendChunk := func(chunk models.StreamChunk) bool {
			select {
			case chunks <- chunk:
				answered = answered || chunk.CarriesAnswer()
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
			if err := answer.Check(data); err != nil {
				sendErr(common.ReadError(err, 0, "codex upstream"))
				return
			}
			var ev codexSSEEvent
			if json.Unmarshal([]byte(data), &ev) != nil {
				continue
			}
			if common.ResponsesModelBegun(ev.Type) {
				models.StreamStarted(ctx)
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
			case "response.completed", "response.incomplete":
				finish := "stop"
				if nextToolIdx > 0 {
					finish = "tool_calls"
				}
				if ev.Type == "response.incomplete" {
					finish = codexIncompleteFinishReason(ev.Response)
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
				failure := sanitizeCodexStreamError(ev.Error)
				if answered && ev.Response != nil {
					// The call costs the account what it used until then.
					failure = failure.WithUsage(ev.Response.ID, codexUsageToModelUsage(ev.Response.Usage))
				}
				sendErr(failure)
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

// codexPlanUsedUp reports whether a 429 says that the plan's usage limit is
// reached. Codex also has limits for some models only, and names the reached one
// in a header: "codex_<name>" is such a limit, anything else the plan's.
func codexPlanUsedUp(body []byte, h http.Header) bool {
	var answer struct {
		Error struct {
			Type string `json:"type"`
		} `json:"error"`
	}
	limit := strings.ReplaceAll(strings.ToLower(strings.TrimSpace(h.Get("x-codex-active-limit"))), "-", "_")
	return json.Unmarshal(body, &answer) == nil && answer.Error.Type == "usage_limit_reached" && !strings.HasPrefix(limit, "codex_")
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
	ID                string      `json:"id"`
	Model             string      `json:"model"`
	Usage             *codexUsage `json:"usage,omitempty"`
	IncompleteDetails *struct {
		Reason string `json:"reason"`
	} `json:"incomplete_details,omitempty"`
}

// codexIncompleteFinishReason maps a response.incomplete event (sent when the
// reply stopped early, for example at max_output_tokens) to the Chat
// Completions finish_reason.
func codexIncompleteFinishReason(resp *codexResponseBody) string {
	if resp != nil && resp.IncompleteDetails != nil && strings.EqualFold(strings.TrimSpace(resp.IncompleteDetails.Reason), "content_filter") {
		return "content_filter"
	}
	return "length"
}

type codexUsage struct {
	InputTokens        models.ReportedCount `json:"input_tokens"`
	OutputTokens       models.ReportedCount `json:"output_tokens"`
	TotalTokens        models.ReportedCount `json:"total_tokens"`
	InputTokensDetails *struct {
		CachedTokens     models.ReportedCount `json:"cached_tokens"`
		CacheWriteTokens models.ReportedCount `json:"cache_write_tokens"`
	} `json:"input_tokens_details"`
}

// UnmarshalJSON never fails: a usage of another form reports nothing, and does not cost
// the answer.
func (u *codexUsage) UnmarshalJSON(data []byte) error {
	type plain codexUsage
	var read plain
	if json.Unmarshal(data, &read) == nil {
		*u = codexUsage(read)
	}
	return nil
}

func codexUsageToModelUsage(u *codexUsage) *models.Usage {
	if u == nil {
		return nil
	}
	out := models.ReportedUsage(u.InputTokens, u.OutputTokens, u.TotalTokens) // not estimated
	if u.InputTokensDetails != nil {
		out.PromptDetails.CachedTokens = u.InputTokensDetails.CachedTokens.Int()
		out.PromptDetails.CacheWriteTokens = u.InputTokensDetails.CacheWriteTokens.Int()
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
