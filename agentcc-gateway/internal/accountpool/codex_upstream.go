package accountpool

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

const (
	codexOriginatorHeader = "codex_cli_rs"
	codexBackendBase      = "https://chatgpt.com"

	// defaultCodexClientVersion is the Codex client version sent upstream. The model
	// list leaves out every model whose minimal_client_version is above it, so one that
	// is too old finds no usable model.
	defaultCodexClientVersion = "0.180.0"
)

var codexVersionPattern = regexp.MustCompile(`^[0-9]{1,6}(\.[0-9]{1,6}){1,3}(-[0-9A-Za-z.]{1,32})?$`)

// codexClientVersion is AGENTCC_CODEX_CLIENT_VERSION when that is a version number, else
// the default.
func codexClientVersion() string {
	if v := strings.TrimSpace(os.Getenv("AGENTCC_CODEX_CLIENT_VERSION")); codexVersionPattern.MatchString(v) {
		return v
	}
	return defaultCodexClientVersion
}

func codexUserAgent() string { return codexOriginatorHeader + "/" + codexClientVersion() }

// codexModelsURL is the model list of the Codex backend at base.
func codexModelsURL(base string) string {
	return base + "/backend-api/codex/models?client_version=" + url.QueryEscape(codexClientVersion())
}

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
// Chat Completions features the ChatGPT Codex backend does not accept
// (temperature, an output token limit, audio input and output, file parts,
// unknown response formats) have no field here: TranslateChatToCodexResponses
// leaves them out and still sends the call. Many SDKs set a temperature on
// every request, and the Messages API requires max_tokens. A format, an effort or
// an image that the backend refuses is left out of a second request (doRequest).
type CodexResponsesRequest struct {
	Model        string                `json:"model"`
	Instructions string                `json:"instructions"`
	Input        []map[string]any      `json:"input"`
	Tools        []map[string]any      `json:"tools,omitempty"`
	ToolChoice   json.RawMessage       `json:"tool_choice,omitempty"`
	Text         *CodexTextConfig      `json:"text,omitempty"`
	Reasoning    *CodexReasoningConfig `json:"reasoning,omitempty"`
	Store        bool                  `json:"store"`
	Stream       bool                  `json:"stream"`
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

	var sysParts []string
	input := make([]map[string]any, 0, len(req.Messages))
	custom := map[string]bool{} // the ids of the calls of custom tools, whose results have a type of their own

	for _, msg := range models.NormalizeLegacyFunctionCalls(req.Messages) {
		role := strings.ToLower(strings.TrimSpace(msg.Role))
		switch role {
		case "system", "developer":
			text := extractMessagePlainText(msg.Content)
			if text != "" {
				sysParts = append(sysParts, text)
			}
		case "user":
			input = append(input, map[string]any{
				"type":    "message",
				"role":    "user",
				"content": translateUserContentToCodex(msg.Content),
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
				if custom[callID] = tc.IsCustom(); custom[callID] {
					input = append(input, map[string]any{
						"type":    "custom_tool_call",
						"call_id": callID,
						"name":    tc.Function.Name,
						"input":   tc.Function.Arguments,
					})
					continue
				}
				input = append(input, map[string]any{
					"type":      "function_call",
					"call_id":   callID,
					"name":      tc.Function.Name,
					"arguments": tc.Function.Arguments,
				})
			}
		case "tool":
			kind := "function_call_output"
			if custom[msg.ToolCallID] {
				kind = "custom_tool_call_output"
			}
			input = append(input, map[string]any{
				"type":    kind,
				"call_id": msg.ToolCallID,
				"output":  extractMessagePlainText(msg.Content),
			})
		default:
			if parts := translateUserContentToCodex(msg.Content); len(parts) > 0 {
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

	var textCfg *CodexTextConfig
	if req.ResponseFormat != nil && strings.TrimSpace(req.ResponseFormat.Type) != "" {
		if fmtCfg := translateResponseFormatToCodex(req.ResponseFormat); fmtCfg != nil {
			textCfg = &CodexTextConfig{Format: fmtCfg}
		}
	}

	var reasoningCfg *CodexReasoningConfig
	if effort := extractReasoningEffort(req.Extra); effort != "" {
		reasoningCfg = &CodexReasoningConfig{Effort: effort}
	}

	return CodexResponsesRequest{
		Model:        model,
		Instructions: instructions,
		Input:        input,
		Tools:        tools,
		ToolChoice:   req.ToolChoice,
		Text:         textCfg,
		Reasoning:    reasoningCfg,
		Store:        false,
		Stream:       true,
	}, nil
}

// translateUserContentToCodex maps the content of a user message to the parts of
// an input message, at least one. A part that cannot be sent, such as an image
// without a url, is left out.
func translateUserContentToCodex(raw json.RawMessage) []map[string]any {
	if len(raw) == 0 {
		return []map[string]any{{"type": "input_text", "text": ""}}
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return []map[string]any{{"type": "input_text", "text": s}}
	}
	var parts []struct {
		Type     string          `json:"type"`
		Text     string          `json:"text"`
		ImageURL json.RawMessage `json:"image_url,omitempty"`
		Detail   string          `json:"detail,omitempty"`
	}
	if err := json.Unmarshal(raw, &parts); err != nil {
		return []map[string]any{{"type": "input_text", "text": extractMessagePlainText(raw)}}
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
				if part.Text != "" {
					out = append(out, map[string]any{
						"type": "input_text",
						"text": part.Text,
					})
				}
				continue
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
			// Files, audio and other parts cannot be sent: keep any text they
			// carry, as extractMessagePlainText does, and skip the rest.
			if part.Text != "" {
				out = append(out, map[string]any{
					"type": "input_text",
					"text": part.Text,
				})
			}
		}
	}
	if len(out) == 0 {
		out = append(out, map[string]any{"type": "input_text", "text": ""})
	}
	return out
}

// translateResponseFormatToCodex maps response_format to text.format. It
// returns nil for a type the Responses API does not have and for a json_schema
// without a readable schema: both are left out.
func translateResponseFormatToCodex(rf *models.ResponseFormat) *CodexTextFormat {
	t := strings.ToLower(strings.TrimSpace(rf.Type))
	switch t {
	case "text", "json_object":
		return &CodexTextFormat{Type: t}
	case "json_schema":
		var js struct {
			Name   string          `json:"name"`
			Schema json.RawMessage `json:"schema"`
			Strict *bool           `json:"strict,omitempty"`
		}
		if json.Unmarshal(rf.JSONSchema, &js) != nil {
			return nil
		}
		if schema := bytes.TrimSpace(js.Schema); len(schema) == 0 || string(schema) == "null" {
			return nil
		}
		return &CodexTextFormat{
			Type:   "json_schema",
			Name:   js.Name,
			Schema: js.Schema,
			Strict: js.Strict,
		}
	default:
		return nil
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

// ChatRouteDrops names what the translation leaves out, for the answer's
// x-agentcc-translation-drops header and the log.
func (p *CodexUpstreamProvider) ChatRouteDrops(req *models.ChatCompletionRequest) (models.ChatRoute, []string) {
	return models.RouteAccount, models.OmittedParams(models.RouteAccount, req)
}

// doRequest sends req as an account's model may take it, and again with less of it
// when OpenAI refuses it with a 400: first without the answer's format and the
// effort, then without the images. A refused request ran nothing. The error of the
// last request is returned. An answer names what was left out for it.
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
	resp, model, err := p.send(ctx, payload)
	var leftOut []string
	if codexRefusesRequest(err) && (payload.Text != nil || payload.Reasoning != nil) {
		leftOut = codexSettingNames(req, payload)
		payload.Text, payload.Reasoning = nil, nil
		ctx = models.NextRequest(ctx)
		resp, model, err = p.send(ctx, payload)
	}
	if codexRefusesRequest(err) && leaveOutCodexImages(payload.Input) {
		leftOut = append(leftOut, "image")
		ctx = models.NextRequest(ctx)
		resp, model, err = p.send(ctx, payload)
	}
	if err == nil && len(leftOut) > 0 {
		models.LeaveOut(ctx, req, leftOut...)
		slog.Info("codex upstream: sent again without what the account does not take", "model", model, "left_out", leftOut)
	}
	return resp, model, err
}

// codexRefusesRequest reports whether err is OpenAI's 400 for a request.
func codexRefusesRequest(err error) bool {
	var refusal *models.APIError
	return errors.As(err, &refusal) && refusal.UpstreamStatus == http.StatusBadRequest
}

// codexSettingNames names the answer's format and the effort of payload as req has
// them, in the words of x-agentcc-translation-drops.
func codexSettingNames(req *models.ChatCompletionRequest, payload CodexResponsesRequest) []string {
	var names []string
	if payload.Text != nil && payload.Text.Format != nil {
		switch payload.Text.Format.Type {
		case "json_object":
			names = append(names, "response_format")
		case "json_schema":
			names = append(names, "json_schema")
		}
	}
	if payload.Reasoning != nil {
		name := "reasoning"
		if extractReasoningEffort(map[string]json.RawMessage{"reasoning_effort": req.Extra["reasoning_effort"]}) != "" {
			name = "reasoning_effort"
		}
		names = append(names, name)
	}
	return names
}

// leaveOutCodexImages leaves only the texts in the user messages of input that have
// an image, and reports whether there was one.
func leaveOutCodexImages(input []map[string]any) bool {
	found := false
	for _, item := range input {
		parts, ok := item["content"].([]map[string]any)
		if !ok {
			continue
		}
		texts := make([]map[string]any, 0, len(parts))
		for _, part := range parts {
			if part["type"] != "input_image" {
				texts = append(texts, part)
			}
		}
		if len(texts) == len(parts) {
			continue
		}
		found = true
		if len(texts) == 0 {
			texts = append(texts, map[string]any{"type": "input_text", "text": ""})
		}
		item["content"] = texts
	}
	return found
}

// send makes one request of payload. Its answer is open when it is a 2xx.
func (p *CodexUpstreamProvider) send(ctx context.Context, payload CodexResponsesRequest) (*http.Response, string, error) {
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
		if ctxErr := ctx.Err(); ctxErr != nil {
			return nil, payload.Model, ctxErr
		}
		return nil, payload.Model, &models.APIError{
			Status:  http.StatusBadGateway,
			Code:    "codex_upstream_unreachable",
			Message: "Failed to reach OpenAI Codex upstream",
		}
	}
	models.ObserveUpstreamHeaders(ctx, resp.Header)
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		defer resp.Body.Close()
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		return nil, payload.Model, parseCodexHTTPError(resp.StatusCode, resp.Header, body, p.accessToken)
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
	scanner.Buffer(make([]byte, 0, common.StreamBuffer), 4*1024*1024)
	for !ended && scanner.Scan() {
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
		if answer.UnmarshalEvent(ctx, data, &ev) != nil {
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
	if !ended { // after its terminal event, how the stream closes no longer matters
		if err := scanner.Err(); err != nil {
			return nil, readError(err)
		}
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		return nil, codexStreamCutShort()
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
		size := 0         // of the last event
		sendChunk := func(chunk models.StreamChunk) bool {
			select {
			case chunks <- chunk:
				answered = answered || chunk.CarriesAnswer()
				answer.Taken(ctx, chunks, size)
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
		scanner.Buffer(make([]byte, 0, common.StreamBuffer), 4*1024*1024)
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
			size = len(data)
			var ev codexSSEEvent
			if answer.UnmarshalEvent(ctx, data, &ev) != nil {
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
				sendChunk(models.StreamChunk{
					ID:      respID,
					Object:  "chat.completion.chunk",
					Created: created,
					Model:   respModel,
					Choices: []models.StreamChoice{{Index: 0, Delta: models.Delta{}, FinishReason: &finish}},
					Usage:   usage,
				})
				return // the answer is complete, however the stream closes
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
		if ctx.Err() != nil {
			return // the caller reads the end of the call from ctx
		}
		if err := scanner.Err(); err != nil {
			sendErr(readError(err))
			return
		}
		sendErr(codexStreamCutShort())
	}()

	return chunks, errCh
}

// codexStreamCutShort is the error of an answer whose stream closed without
// response.completed or response.incomplete: a part of it may be missing.
func codexStreamCutShort() *models.APIError {
	return models.ErrStreamEnded("OpenAI Codex upstream stream ended before the response completed")
}

// readError is err, which ended an answer of an account. When the gateway had let that
// answer wait for memory, it says nothing about the account (models.NotTheProviders).
func readError(err error) error {
	if answer.HasWaited(err) {
		return common.ReadError(err, 0, "upstream")
	}
	return err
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

func normalizeCodexResponsesPayload(reqBody []byte) ([]byte, error) {
	var payload map[string]json.RawMessage
	if err := json.Unmarshal(reqBody, &payload); err != nil {
		return nil, &models.APIError{Status: http.StatusBadRequest, Code: "invalid_request", Message: "request body must be valid JSON"}
	}
	if raw, ok := payload["model"]; ok {
		var model string
		if json.Unmarshal(raw, &model) == nil {
			if prefix, suffix, found := strings.Cut(strings.TrimSpace(model), "/"); found && (strings.EqualFold(prefix, "openai") || strings.EqualFold(prefix, "openai-codex") || strings.EqualFold(prefix, "codex")) {
				model = strings.TrimSpace(suffix)
			}
			if model != "" {
				payload["model"], _ = json.Marshal(model)
			}
		}
	}
	// The Codex backend takes only a list of items, not the plain string that
	// the Responses API also accepts.
	var text string
	if raw, ok := payload["input"]; ok && json.Unmarshal(raw, &text) == nil && !bytes.Equal(bytes.TrimSpace(raw), []byte("null")) {
		payload["input"], _ = json.Marshal([]map[string]any{{
			"type":    "message",
			"role":    "user",
			"content": []map[string]any{{"type": "input_text", "text": text}},
		}})
	}
	payload["store"], _ = json.Marshal(false)
	payload["stream"], _ = json.Marshal(true)
	if raw, ok := payload["instructions"]; !ok || strings.TrimSpace(extractMessagePlainText(raw)) == "" {
		payload["instructions"], _ = json.Marshal("You are a helpful assistant.")
	}
	for _, unsupported := range []string{
		"temperature",
		"top_p",
		"max_output_tokens",
		"max_tokens",
		"conversation",
		"prompt",
		"previous_response_id",
	} {
		delete(payload, unsupported)
	}
	return json.Marshal(payload)
}

func applyCodexUpstreamHeaders(req *http.Request, accountID string) {
	req.Header.Set("OpenAI-Beta", codexOpenAIBetaHeader)
	req.Header.Set("originator", codexOriginatorHeader)
	if accountID != "" {
		req.Header.Set("ChatGPT-Account-Id", accountID)
	}
}

// codexDoneItem is one finished item of a streamed answer's output.
type codexDoneItem struct {
	Index int             `json:"output_index"`
	Item  json.RawMessage `json:"item"`
}

// withStreamedOutput is response with items as its output when it has none of
// its own: the Codex backend can finish with an empty or null output after it
// has streamed every item.
func withStreamedOutput(response json.RawMessage, items []codexDoneItem) json.RawMessage {
	var fields map[string]json.RawMessage
	var output []json.RawMessage
	if len(items) == 0 || json.Unmarshal(response, &fields) != nil || fields == nil {
		return response
	}
	if raw, ok := fields["output"]; ok && (json.Unmarshal(raw, &output) != nil || len(output) > 0) {
		return response
	}
	slices.SortStableFunc(items, func(a, b codexDoneItem) int { return a.Index - b.Index })
	for _, it := range items {
		output = append(output, it.Item)
	}
	fields["output"], _ = json.Marshal(output)
	filled, err := json.Marshal(fields)
	if err != nil {
		return response
	}
	return filled
}

func aggregateCodexResponsesSSE(body []byte) ([]byte, error) {
	trimmed := bytes.TrimSpace(body)
	if len(trimmed) == 0 {
		return nil, codexStreamCutShort()
	}
	if trimmed[0] == '{' && !bytes.Contains(body, []byte("data:")) {
		return trimmed, nil
	}
	if !bytes.Contains(body, []byte("data:")) {
		return nil, codexStreamCutShort()
	}
	var items []codexDoneItem
	for _, line := range bytes.Split(body, []byte("\n")) {
		line = bytes.TrimSpace(line)
		if !bytes.HasPrefix(line, []byte("data:")) {
			continue
		}
		data := bytes.TrimSpace(bytes.TrimPrefix(line, []byte("data:")))
		if len(data) == 0 || bytes.Equal(data, []byte("[DONE]")) {
			continue
		}
		var ev struct {
			Type     string          `json:"type"`
			Response json.RawMessage `json:"response"`
			Error    *codexSSEError  `json:"error"`
			codexDoneItem
		}
		if json.Unmarshal(data, &ev) != nil {
			continue
		}
		switch ev.Type {
		case "response.output_item.done":
			if len(ev.Item) > 0 {
				items = append(items, ev.codexDoneItem)
			}
		case "response.completed":
			if len(ev.Response) > 0 {
				return withStreamedOutput(ev.Response, items), nil
			}
		case "response.failed", "error":
			evErr := ev.Error
			if evErr == nil && len(ev.Response) > 0 {
				var failedResp struct {
					Error *codexSSEError `json:"error"`
				}
				if json.Unmarshal(ev.Response, &failedResp) == nil {
					evErr = failedResp.Error
				}
			}
			return nil, sanitizeCodexStreamError(evErr)
		}
	}
	return nil, codexStreamCutShort()
}

type codexHTTPErrorDetail struct {
	Type     string          `json:"type"`
	Code     string          `json:"code"`
	Message  string          `json:"message"`
	ResetsAt json.RawMessage `json:"resets_at"`
	ResetsIn json.RawMessage `json:"resets_in_seconds"`
}

func parseCodexResetAfter(detail codexHTTPErrorDetail, now time.Time) (retry string, retrySec int) {
	if len(detail.ResetsIn) > 0 {
		var text string
		if json.Unmarshal(detail.ResetsIn, &text) != nil {
			text = string(detail.ResetsIn)
		}
		if f, err := strconv.ParseFloat(strings.TrimSpace(text), 64); err == nil && f > 0 {
			sec := int(f)
			if sec < 1 {
				sec = 1
			}
			return strconv.Itoa(sec), sec
		}
	}
	if len(detail.ResetsAt) == 0 || bytes.Equal(bytes.TrimSpace(detail.ResetsAt), []byte("null")) {
		return "", 0
	}
	var text string
	if json.Unmarshal(detail.ResetsAt, &text) == nil && strings.TrimSpace(text) != "" {
		if t, err := time.Parse(time.RFC3339, strings.TrimSpace(text)); err == nil {
			sec := int(t.Sub(now).Seconds())
			if sec < 1 {
				sec = 1
			}
			return strconv.Itoa(sec), sec
		}
		if n, err := strconv.ParseInt(strings.TrimSpace(text), 10, 64); err == nil {
			sec := int(time.Unix(n, 0).Sub(now).Seconds())
			if sec < 1 {
				sec = 1
			}
			return strconv.Itoa(sec), sec
		}
	}
	var n json.Number
	if json.Unmarshal(detail.ResetsAt, &n) == nil {
		if f, err := strconv.ParseFloat(string(n), 64); err == nil && f > 0 {
			sec := int(time.Unix(int64(f), 0).Sub(now).Seconds())
			if sec < 1 {
				sec = 1
			}
			return strconv.Itoa(sec), sec
		}
	}
	return "", 0
}

func parseCodexHTTPError(status int, headers http.Header, body []byte, secret string) *models.APIError {
	detail := codexHTTPErrorDetail{}
	_ = json.Unmarshal(body, &detail)
	var envelope struct {
		Error json.RawMessage `json:"error"`
	}
	if json.Unmarshal(body, &envelope) == nil && len(envelope.Error) > 0 {
		var nested codexHTTPErrorDetail
		if json.Unmarshal(envelope.Error, &nested) == nil {
			if nested.Type != "" {
				detail.Type = nested.Type
			}
			if nested.Code != "" {
				detail.Code = nested.Code
			}
			if nested.Message != "" {
				detail.Message = nested.Message
			}
			if len(nested.ResetsAt) > 0 {
				detail.ResetsAt = nested.ResetsAt
			}
			if len(nested.ResetsIn) > 0 {
				detail.ResetsIn = nested.ResetsIn
			}
		}
	}
	code := strings.TrimSpace(detail.Code)
	if code == "" {
		code = strings.TrimSpace(detail.Type)
	}
	if code == "" {
		code = "codex_upstream_error"
	}
	if status == http.StatusTooManyRequests && !strings.EqualFold(code, "codex_quota_exceeded") {
		code = "codex_upstream_error"
	}
	if status == http.StatusTooManyRequests && codexPlanUsedUp(body, headers) {
		code = "codex_quota_exceeded"
	} else if status == http.StatusTooManyRequests && (strings.EqualFold(detail.Type, "usage_limit_reached") || strings.EqualFold(detail.Code, "usage_limit_reached")) {
		limit := strings.ToLower(strings.TrimSpace(headers.Get("x-codex-active-limit")))
		if limit == "" || !strings.HasPrefix(strings.ReplaceAll(limit, "-", "_"), "codex_") {
			code = "codex_quota_exceeded"
		} else {
			code = "codex_upstream_error"
		}
	}
	message := fmt.Sprintf("OpenAI Codex upstream returned HTTP %d", status)
	err := &models.APIError{
		Status: status, UpstreamStatus: status, ProviderStatus: status, Code: common.RedactProviderText(code, secret),
		Message: message, UpstreamHeaders: models.CopyRateLimitHeaders(headers), RetryAfter: strings.TrimSpace(headers.Get("Retry-After")),
	}
	if retry, sec := parseCodexResetAfter(detail, time.Now().UTC()); err.RetryAfter == "" && retry != "" {
		err.RetryAfter, err.RetryAfterSec = retry, sec
	}
	return err
}

func (p *CodexUpstreamProvider) CreateResponse(ctx context.Context, reqBody []byte) ([]byte, int, error) {
	if !isAllowedCodexEndpoint(p.endpointURL) {
		return nil, http.StatusBadGateway, &models.APIError{Status: http.StatusBadGateway, Code: "codex_unsafe_endpoint", Message: "Codex upstream endpoint must be pinned"}
	}
	body, err := normalizeCodexResponsesPayload(reqBody)
	if err != nil {
		return nil, http.StatusBadRequest, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, p.endpointURL, bytes.NewReader(body))
	if err != nil {
		return nil, 0, err
	}
	req.Header.Set("Authorization", "Bearer "+p.accessToken)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "text/event-stream")
	applyCodexUpstreamHeaders(req, p.chatGPTAccountID)
	resp, err := common.DoStream(p.httpClient, req)
	if err != nil {
		if ctxErr := ctx.Err(); ctxErr != nil {
			return nil, 0, ctxErr
		}
		return nil, http.StatusBadGateway, &models.APIError{Status: http.StatusBadGateway, Code: "codex_upstream_unreachable", Message: "Failed to reach OpenAI Codex upstream"}
	}
	defer resp.Body.Close()
	models.ObserveUpstreamHeaders(ctx, resp.Header)
	respBody, readErr := answer.Read(ctx, resp, 10*1024*1024)
	if readErr != nil {
		return nil, resp.StatusCode, readErr
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, resp.StatusCode, parseCodexHTTPError(resp.StatusCode, resp.Header, respBody, p.accessToken)
	}
	agg, aggErr := aggregateCodexResponsesSSE(respBody)
	if aggErr != nil {
		status := http.StatusBadGateway
		var apiErr *models.APIError
		if errors.As(aggErr, &apiErr) && apiErr != nil && apiErr.Status > 0 {
			status = apiErr.Status
		}
		return nil, status, aggErr
	}
	return agg, resp.StatusCode, nil
}

func (p *CodexUpstreamProvider) StreamResponse(ctx context.Context, reqBody []byte) (io.ReadCloser, int, error) {
	if !isAllowedCodexEndpoint(p.endpointURL) {
		return nil, http.StatusBadGateway, &models.APIError{Status: http.StatusBadGateway, Code: "codex_unsafe_endpoint", Message: "Codex upstream endpoint must be pinned"}
	}
	body, err := normalizeCodexResponsesPayload(reqBody)
	if err != nil {
		return nil, http.StatusBadRequest, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, p.endpointURL, bytes.NewReader(body))
	if err != nil {
		return nil, 0, err
	}
	req.Header.Set("Authorization", "Bearer "+p.accessToken)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "text/event-stream")
	applyCodexUpstreamHeaders(req, p.chatGPTAccountID)
	resp, err := common.DoStream(p.httpClient, req)
	if err != nil {
		if ctxErr := ctx.Err(); ctxErr != nil {
			return nil, 0, ctxErr
		}
		return nil, http.StatusBadGateway, &models.APIError{Status: http.StatusBadGateway, Code: "codex_upstream_unreachable", Message: "Failed to reach OpenAI Codex upstream"}
	}
	models.ObserveUpstreamHeaders(ctx, resp.Header)
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		body, _ := answer.Read(ctx, resp, 4096)
		resp.Body.Close()
		return nil, resp.StatusCode, parseCodexHTTPError(resp.StatusCode, resp.Header, body, p.accessToken)
	}
	models.MarkStreamAccepted(ctx)
	return resp.Body, resp.StatusCode, nil
}
