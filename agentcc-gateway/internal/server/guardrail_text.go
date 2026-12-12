package server

import (
	"bytes"
	"encoding/json"
	"maps"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/translation"
)

// The routes that forward the client's own body leave rc.Request nil and
// rc.Response holding usage only, so a guardrail would check nothing. These
// give the guardrails the text of the request and the response instead, in
// rc.GuardrailRequest and rc.GuardrailResponse.

// anthropicUninspectableMessage is both the capability reason and the whole
// client-visible text when a native Messages body cannot be read for
// inspection. It never carries any of the body.
const anthropicUninspectableMessage = "Messages request could not be read for inspection"

// guardrailRequest is the inspection view for native Anthropic requests. A
// body the translator cannot read gives nil, leaving validation to upstream
// unless a blocking policy needs the view (see AnthropicMessages).
func guardrailRequest(dialect string, body []byte) *models.ChatCompletionRequest {
	t, ok := translation.InboundFor(dialect)
	if !ok {
		return nil
	}
	req, _, err := t.RequestToCanonical(body)
	if err != nil {
		return nil
	}
	return req
}

// responsesGuardrailRequest is the text of a Responses request: its
// instructions, then each input item, a plain string input included.
func responsesGuardrailRequest(req *models.ResponsesRequest) *models.ChatCompletionRequest {
	return responsesTextView(req, false)
}

func selectedResponsesGuardrailRequest(req *models.ResponsesRequest) *models.ChatCompletionRequest {
	return responsesTextView(req, true)
}

func responsesTextView(req *models.ResponsesRequest, selected bool) *models.ChatCompletionRequest {
	out := &models.ChatCompletionRequest{Model: req.Model}
	if selected {
		out.User, out.Stream = req.User, req.Stream
		out.Temperature, out.TopP = req.Temperature, req.TopP
		// Keep evaluator context and empty messages only in the selected view.
		// Legacy org/static checks retain the dev projection, not this envelope.
		out.Extra = make(map[string]json.RawMessage)
		if len(req.Metadata) > 0 {
			out.Extra["metadata"] = req.Metadata
		}
		if req.MaxOutputTokens != nil {
			out.Extra["max_output_tokens"], _ = json.Marshal(req.MaxOutputTokens)
		}
		if req.Store != nil {
			out.Extra["store"], _ = json.Marshal(req.Store)
		}
		if req.PreviousResponseID != "" {
			out.Extra["previous_response_id"], _ = json.Marshal(req.PreviousResponseID)
		}
	}
	if req.Instructions != "" {
		out.Messages = append(out.Messages, textMessage("system", req.Instructions))
	}
	var input string
	if json.Unmarshal(req.Input, &input) == nil {
		if input != "" || selected {
			out.Messages = append(out.Messages, textMessage("user", input))
		}
		return out
	}
	var rawItems []json.RawMessage
	if json.Unmarshal(req.Input, &rawItems) != nil {
		return out
	}
	type responsesItem struct {
		Type      string          `json:"type"`
		Role      json.RawMessage `json:"role"`
		Name      json.RawMessage `json:"name"`
		Content   json.RawMessage `json:"content"`
		Input     json.RawMessage `json:"input"`
		Output    json.RawMessage `json:"output"`
		Outputs   json.RawMessage `json:"outputs"`
		Error     json.RawMessage `json:"error"`
		Arguments json.RawMessage `json:"arguments"`
		Code      json.RawMessage `json:"code"`
		Reason    json.RawMessage `json:"reason"`
		Action    json.RawMessage `json:"action"`
		Tools     json.RawMessage `json:"tools"`
	}
	appendText := func(role, name, text string) {
		if text == "" {
			return
		}
		msg := textMessage(role, text)
		msg.Name = name
		out.Messages = append(out.Messages, msg)
	}
	for _, rawItem := range rawItems {
		var item responsesItem
		if json.Unmarshal(rawItem, &item) != nil {
			continue
		}
		switch item.Type {
		case "function_call_output":
			appendText("tool", "", toolOutputText(item.Output))
			continue
		case "function_call":
			appendText("assistant", "", rawArgumentText(item.Arguments))
			continue
		case "custom_tool_call_output", "local_shell_call_output", "shell_call_output", "apply_patch_call_output":
			appendText("tool", "", toolOutputText(item.Output))
		case "custom_tool_call":
			appendText("assistant", "", toolOutputText(item.Input))
		case "local_shell_call", "shell_call":
			appendText("assistant", "", shellActionText(item.Action))
		case "mcp_call":
			appendText("assistant", "", rawArgumentText(item.Arguments))
			appendText("tool", rawString(item.Name), joinNonEmpty(toolOutputText(item.Output), toolOutputText(item.Error)))
		case "mcp_call_output":
			appendText("tool", rawString(item.Name), joinNonEmpty(toolOutputText(item.Output), toolOutputText(item.Error)))
		case "mcp_approval_request":
			appendText("assistant", "", rawArgumentText(item.Arguments))
		case "mcp_approval_response":
			appendText("user", "", rawString(item.Reason))
		case "mcp_list_tools":
			appendText("tool", "", joinNonEmpty(mcpToolsText(item.Tools), toolOutputText(item.Error)))
		case "code_interpreter_call":
			appendText("assistant", "", rawString(item.Code))
			appendText("tool", "", toolOutputText(item.Outputs))
		}
		// Tool-specific fields supplement the item's own message content.
		// Only the two function items above historically replace content.
		role, text := rawString(item.Role), contentText(item.Content)
		if role == "" {
			role = "user"
		}
		if text != "" || (selected && (item.Type == "" || item.Type == "message")) {
			out.Messages = append(out.Messages, textMessage(role, text))
		}
	}
	return out
}

func toolOutputText(raw json.RawMessage) string {
	return structuredToolText(raw, true)
}

// Decode once, then visit string leaves at every depth accepted by encoding/json.
// UseNumber keeps unrelated numeric fields out of floating-point conversion.
func structuredToolText(raw json.RawMessage, outputParts bool) string {
	if len(raw) == 0 {
		return ""
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var value any
	if err := dec.Decode(&value); err != nil {
		return ""
	}
	var texts []string
	var walk func(any)
	walk = func(value any) {
		switch v := value.(type) {
		case string:
			if v != "" {
				texts = append(texts, v)
			}
		case []any:
			for _, elem := range v {
				walk(elem)
			}
		case map[string]any:
			// Keep the established order for known fields, then visit all
			// remaining fields in stable order on this private decoded copy.
			if outputParts {
				stripToolPartMetadata(v)
			}
			for _, key := range []string{"text", "stdout", "stderr", "logs", "message", "content", "output", "error"} {
				if child, ok := v[key]; ok {
					walk(child)
					delete(v, key)
				}
			}
			for _, key := range slices.Sorted(maps.Keys(v)) {
				walk(v[key])
			}
		}
	}
	walk(value)
	return strings.Join(texts, "\n")
}

// Keep captions, descriptions and arbitrary structured data. Only remove
// binary strings and the fixed wire labels of recognized output parts.
func stripToolPartMetadata(obj map[string]any) {
	kind, _ := obj["type"].(string)
	switch kind {
	case "image", "input_image", "audio", "input_audio":
		if obj["data"] != nil || obj["image_url"] != nil || obj["audio_base64"] != nil || obj["image_base64"] != nil {
			for _, key := range []string{"type", "data", "mimeType", "mime_type"} {
				if _, ok := obj[key].(string); ok {
					delete(obj, key)
				}
			}
		}
	case "text", "input_text", "output_text":
		if obj["text"] != nil {
			delete(obj, "type")
		}
	case "logs", "exit", "mcp_tool_error":
		if obj["logs"] != nil || obj["exit_code"] != nil || obj["message"] != nil {
			delete(obj, "type")
		}
	}
	for _, key := range []string{"image_url", "file_data", "b64_json", "image_base64", "audio_base64"} {
		if _, ok := obj[key].(string); ok {
			delete(obj, key)
		}
	}
}

func rawString(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return s
	}
	return ""
}

func rawArgumentText(raw json.RawMessage) string {
	trimmed := strings.TrimSpace(string(raw))
	if trimmed == "" || trimmed == "null" {
		return ""
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return s
	}
	if strings.HasPrefix(trimmed, "{") || strings.HasPrefix(trimmed, "[") {
		return trimmed
	}
	return ""
}

func shellActionText(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	var action struct {
		Command  json.RawMessage `json:"command"`
		Commands json.RawMessage `json:"commands"`
	}
	if json.Unmarshal(raw, &action) != nil {
		return ""
	}
	var parts []string
	if cmd := rawStringSlice(action.Command); len(cmd) > 0 {
		parts = append(parts, strings.Join(cmd, " "))
	}
	parts = append(parts, rawStringSlice(action.Commands)...)
	return strings.Join(parts, "\n")
}

func rawStringSlice(raw json.RawMessage) []string {
	if len(raw) == 0 {
		return nil
	}
	var elems []json.RawMessage
	if json.Unmarshal(raw, &elems) != nil {
		return nil
	}
	var out []string
	for _, elem := range elems {
		if s := rawString(elem); s != "" {
			out = append(out, s)
		}
	}
	return out
}

func mcpToolsText(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	var rawTools []json.RawMessage
	if json.Unmarshal(raw, &rawTools) != nil {
		return ""
	}
	var parts []string
	for _, rawTool := range rawTools {
		var tool struct {
			Name        json.RawMessage `json:"name"`
			Description json.RawMessage `json:"description"`
			InputSchema json.RawMessage `json:"input_schema"`
		}
		if json.Unmarshal(rawTool, &tool) != nil {
			continue
		}
		// Schema examples and property values are text, not output parts.
		schema := structuredToolText(tool.InputSchema, false)
		if text := joinNonEmpty(rawString(tool.Name), rawString(tool.Description), schema); text != "" {
			parts = append(parts, text)
		}
	}
	return strings.Join(parts, "\n")
}

func joinNonEmpty(parts ...string) string {
	var nonEmpty []string
	for _, p := range parts {
		if p != "" {
			nonEmpty = append(nonEmpty, p)
		}
	}
	return strings.Join(nonEmpty, "\n")
}

// textInputMessages projects only actual text, never token IDs as imaginary
// words. Empty strings are inspectable text; empty arrays, null, numeric token
// vectors/batches and malformed forms have no text projection. Their existing
// provider validation/forwarding is unchanged unless a selected policy requires
// blocking input inspection.
func textInputMessages(raw json.RawMessage) ([]models.Message, bool) {
	trimmed := strings.TrimSpace(string(raw))
	if strings.HasPrefix(trimmed, `"`) {
		var text string
		if json.Unmarshal(raw, &text) == nil {
			return []models.Message{textMessage("user", text)}, true
		}
	}
	var parts []json.RawMessage
	if json.Unmarshal(raw, &parts) != nil || len(parts) == 0 {
		return nil, false
	}
	messages := make([]models.Message, 0, len(parts))
	for _, part := range parts {
		var text string
		if !strings.HasPrefix(strings.TrimSpace(string(part)), `"`) || json.Unmarshal(part, &text) != nil {
			return nil, false
		}
		messages = append(messages, textMessage("user", text))
	}
	return messages, true
}

func embeddingGuardrailRequest(req *models.EmbeddingRequest) (*models.ChatCompletionRequest, bool) {
	messages, inspectable := textInputMessages(req.Input)
	return &models.ChatCompletionRequest{Model: req.Model, User: req.User, Messages: messages}, inspectable
}

func speechGuardrailRequest(req *models.SpeechRequest) *models.ChatCompletionRequest {
	return &models.ChatCompletionRequest{Model: req.Model, Messages: []models.Message{textMessage("user", req.Input)}}
}

// contentText is the text of a content value: a string, or parts that carry
// a "text" field (input_text, output_text, text).
func contentText(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return s
	}
	var parts []struct {
		Text string `json:"text"`
	}
	if json.Unmarshal(raw, &parts) != nil {
		return ""
	}
	texts := make([]string, 0, len(parts))
	for _, p := range parts {
		if p.Text != "" {
			texts = append(texts, p.Text)
		}
	}
	return strings.Join(texts, "\n")
}

func textMessage(role, text string) models.Message {
	content, _ := json.Marshal(text)
	return models.Message{Role: role, Content: content}
}

// assistantText is a response's text in the shape the output guardrails read.
func assistantText(text string) *models.ChatCompletionResponse {
	if text == "" {
		return nil
	}
	return &models.ChatCompletionResponse{Choices: []models.Choice{{Message: textMessage("assistant", text)}}}
}

// anthropicResponseText is the text blocks of a Messages API response.
func anthropicResponseText(body []byte) string {
	var resp struct {
		Content json.RawMessage `json:"content"`
	}
	if json.Unmarshal(body, &resp) != nil {
		return ""
	}
	return contentText(resp.Content)
}

// responsesOutputText is the text of each message item in a Responses API
// response.
func responsesOutputText(body []byte) string {
	var resp struct {
		Output []struct {
			Type    string          `json:"type"`
			Content json.RawMessage `json:"content"`
		} `json:"output"`
	}
	if json.Unmarshal(body, &resp) != nil {
		return ""
	}
	var texts []string
	for _, item := range resp.Output {
		if item.Type == "message" {
			if t := contentText(item.Content); t != "" {
				texts = append(texts, t)
			}
		}
	}
	return strings.Join(texts, "\n")
}

// genaiResponseText is the text parts of each candidate in a GenAI response.
func genaiResponseText(body []byte) string {
	var resp struct {
		Candidates []struct {
			Content struct {
				Parts json.RawMessage `json:"parts"`
			} `json:"content"`
		} `json:"candidates"`
	}
	if json.Unmarshal(body, &resp) != nil {
		return ""
	}
	var texts []string
	for _, c := range resp.Candidates {
		if t := contentText(c.Content.Parts); t != "" {
			texts = append(texts, t)
		}
	}
	return strings.Join(texts, "\n")
}
