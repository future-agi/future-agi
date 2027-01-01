package server

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"maps"
	"net/http"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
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
	if selected {
		n := len(out.Messages)
		for _, rawItem := range rawItems {
			if alwaysGivesMessage(rawItem) {
				n++
			}
		}
		out.Messages = append(make([]models.Message, 0, n), out.Messages...)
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
		Operation json.RawMessage `json:"operation"`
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
		case "apply_patch_call":
			appendText("assistant", "", applyPatchOperationText(item.Operation))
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
		role, text := rawString(item.Role), itemText(item.Content)
		if role == "" {
			role = "user"
		}
		if text != "" || (selected && (item.Type == "" || item.Type == "message")) {
			out.Messages = append(out.Messages, textMessage(role, text))
		}
	}
	if len(out.Messages) == 0 {
		out.Messages = nil // the checks see null, not an empty list
	}
	return out
}

// alwaysGivesMessage says whether the selected view has a message for a Responses
// input item even when the item has no text. The others have one only for a text.
func alwaysGivesMessage(item json.RawMessage) bool {
	if !bytes.HasPrefix(item, []byte("{")) {
		return bytes.Equal(item, []byte("null")) // read as an empty item
	}
	switch string(models.FieldValue(item, "type")) {
	case "", "null", `""`, `"message"`:
		return true
	}
	return false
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
// verified binary media blobs and the fixed wire labels of recognized output parts.
func stripToolPartMetadata(obj map[string]any) {
	kind, _ := obj["type"].(string)
	switch kind {
	case "image", "input_image", "audio", "input_audio":
		strippedMedia := false
		if s, ok := obj["data"].(string); ok && isBinaryMediaPayload(s) {
			delete(obj, "data")
			strippedMedia = true
		}
		if s, ok := obj["image_url"].(string); ok && isBinaryMediaDataURL(s) {
			delete(obj, "image_url")
			strippedMedia = true
		}
		for _, key := range []string{"audio_base64", "image_base64"} {
			if s, ok := obj[key].(string); ok && isBinaryMediaPayload(s) {
				delete(obj, key)
				strippedMedia = true
			}
		}
		if strippedMedia {
			delete(obj, "type")
			for _, key := range []string{"mimeType", "mime_type"} {
				if m, ok := obj[key].(string); ok && isBinaryMediaMIME(m) {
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
	if s, ok := obj["image_url"].(string); ok && isBinaryMediaDataURL(s) {
		delete(obj, "image_url")
	}
	for _, key := range []string{"file_data", "b64_json", "image_base64", "audio_base64"} {
		if s, ok := obj[key].(string); ok && isBinaryMediaPayload(s) {
			delete(obj, key)
		}
	}
}

func isBinaryMediaMIME(mime string) bool {
	base, _, _ := strings.Cut(strings.ToLower(strings.TrimSpace(mime)), ";")
	base = strings.TrimSpace(base)
	if base == "" || base == "image/svg+xml" {
		return false
	}
	return strings.HasPrefix(base, "image/") ||
		strings.HasPrefix(base, "audio/") ||
		strings.HasPrefix(base, "video/") ||
		base == "application/pdf" ||
		base == "application/octet-stream" ||
		base == "application/zip" ||
		base == "application/gzip"
}

func isBinaryMediaDataURL(s string) bool {
	trimmed := strings.TrimSpace(s)
	if len(trimmed) < 5 || !strings.EqualFold(trimmed[:5], "data:") {
		return false
	}
	meta, payload, ok := strings.Cut(trimmed[5:], ",")
	if !ok {
		return false
	}
	lowerMeta := strings.ToLower(strings.TrimSpace(meta))
	if !strings.HasSuffix(lowerMeta, ";base64") {
		return false
	}
	mime := strings.TrimSuffix(lowerMeta, ";base64")
	if !isBinaryMediaMIME(mime) {
		return false
	}
	return isBinaryMediaBase64(payload)
}

func isBinaryMediaPayload(s string) bool {
	return isBinaryMediaDataURL(s) || isBinaryMediaBase64(s)
}

func isBinaryMediaBase64(s string) bool {
	var prefix [64]byte
	prefixLen := 0
	total := 0
	padCount := 0
	isURL := false
	for i := 0; i < len(s); i++ {
		c := s[i]
		if c == ' ' || c == '\t' || c == '\r' || c == '\n' {
			continue
		}
		if c == '=' {
			padCount++
			if padCount > 2 {
				return false
			}
			total++
			if prefixLen < len(prefix) {
				prefix[prefixLen] = c
				prefixLen++
			}
			continue
		}
		if padCount > 0 {
			return false
		}
		switch {
		case (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '+' || c == '/':
		case c == '-' || c == '_':
			isURL = true
		default:
			return false
		}
		total++
		if prefixLen < len(prefix) {
			prefix[prefixLen] = c
			prefixLen++
		}
	}
	if total < 4 || total%4 == 1 {
		return false
	}
	if padCount > 0 && total%4 != 0 {
		return false
	}
	sample := string(prefix[:prefixLen])
	if total > len(prefix) {
		sample = string(prefix[:prefixLen-(prefixLen%4)])
	}
	enc := base64.StdEncoding
	if isURL {
		enc = base64.URLEncoding
	}
	if padCount == 0 && len(sample)%4 != 0 {
		if isURL {
			enc = base64.RawURLEncoding
		} else {
			enc = base64.RawStdEncoding
		}
	}
	decoded, err := enc.DecodeString(sample)
	if err != nil {
		return false
	}
	return hasBinaryMediaMagic(decoded)
}

func hasBinaryMediaMagic(b []byte) bool {
	switch {
	case len(b) >= 8 && bytes.Equal(b[:8], []byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n'}):
		return true
	case len(b) >= 3 && b[0] == 0xff && b[1] == 0xd8 && b[2] == 0xff:
		return true
	case len(b) >= 6 && (bytes.Equal(b[:6], []byte("GIF87a")) || bytes.Equal(b[:6], []byte("GIF89a"))):
		return true
	case len(b) >= 12 && bytes.Equal(b[:4], []byte("RIFF")) &&
		(bytes.Equal(b[8:12], []byte("WEBP")) || bytes.Equal(b[8:12], []byte("WAVE")) || bytes.Equal(b[8:12], []byte("AVI "))):
		return true
	case len(b) >= 14 && b[0] == 'B' && b[1] == 'M' && b[6] == 0 && b[7] == 0 && b[8] == 0 && b[9] == 0:
		return true
	case len(b) >= 4 && (bytes.Equal(b[:4], []byte{'I', 'I', '*', 0x00}) || bytes.Equal(b[:4], []byte{'M', 'M', 0x00, '*'})):
		return true
	case len(b) >= 4 && bytes.Equal(b[:4], []byte{0x00, 0x00, 0x01, 0x00}):
		return true
	case len(b) >= 5 && bytes.Equal(b[:5], []byte("%PDF-")):
		return true
	case len(b) >= 5 && bytes.Equal(b[:3], []byte("ID3")) && b[3] < 0x10 && b[4] < 0x10:
		return true
	case len(b) >= 2 && b[0] == 0xff && (b[1] == 0xfb || b[1] == 0xf3 || b[1] == 0xf2):
		return true
	case len(b) >= 4 && (bytes.Equal(b[:4], []byte("OggS")) || bytes.Equal(b[:4], []byte("fLaC"))):
		return true
	case len(b) >= 8 && bytes.Equal(b[4:8], []byte("ftyp")):
		return true
	case len(b) >= 4 && bytes.Equal(b[:4], []byte{'P', 'K', 0x03, 0x04}):
		return true
	case len(b) >= 3 && b[0] == 0x1f && b[1] == 0x8b && b[2] == 0x08:
		return true
	case len(b) >= 4 && bytes.Equal(b[:4], []byte{0x1a, 0x45, 0xdf, 0xa3}):
		return true
	default:
		return false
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
		Command          json.RawMessage            `json:"command"`
		Commands         json.RawMessage            `json:"commands"`
		WorkingDirectory json.RawMessage            `json:"working_directory"`
		User             json.RawMessage            `json:"user"`
		Env              map[string]json.RawMessage `json:"env"`
	}
	if json.Unmarshal(raw, &action) != nil {
		return ""
	}
	var parts []string
	if cmd := rawStringSlice(action.Command); len(cmd) > 0 {
		parts = append(parts, strings.Join(cmd, " "))
	} else if cmdStr := rawString(action.Command); cmdStr != "" {
		parts = append(parts, cmdStr)
	}
	parts = append(parts, rawStringSlice(action.Commands)...)
	if wd := rawString(action.WorkingDirectory); wd != "" {
		parts = append(parts, wd)
	}
	if user := rawString(action.User); user != "" {
		parts = append(parts, user)
	}
	if len(action.Env) > 0 {
		for _, key := range slices.Sorted(maps.Keys(action.Env)) {
			if val := rawString(action.Env[key]); val != "" {
				parts = append(parts, key+"="+val)
			} else if key != "" {
				parts = append(parts, key)
			}
		}
	}
	return strings.Join(parts, "\n")
}

func applyPatchOperationText(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	var op struct {
		Path json.RawMessage `json:"path"`
		Diff json.RawMessage `json:"diff"`
	}
	if json.Unmarshal(raw, &op) == nil {
		if text := joinNonEmpty(rawString(op.Path), rawString(op.Diff)); text != "" {
			return text
		}
	}
	return structuredToolText(raw, false)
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
	chat, _ := requestview.Speech(req).ChatRequest(context.Background())
	return chat
}

// selectSpeech gives rc the view of req that key policies and checks read. It is made when
// one of them is expected to read it, and else by the first one that does. It is what the
// caller sent, also when a check has rewritten req before that.
func (h *Handlers) selectSpeech(r *http.Request, rc *models.RequestContext, req *models.SpeechRequest) {
	if h.selectedRequestIsRead(r, rc) {
		rc.SetSelectedGuardrailRequest(speechGuardrailRequest(req))
		return
	}
	sent := *req
	if checksOfCaller(h.engine)(r) == middleware.RewritingChecks {
		sent.Options = maps.Clone(req.Options)
	}
	rc.MakeSelectedGuardrailRequest(func() { rc.SetSelectedGuardrailRequest(speechGuardrailRequest(&sent)) })
}

// itemText is the text of an input item's content (models.EachText), a text on
// each line.
func itemText(content json.RawMessage) string {
	var texts []string
	models.EachText(content, func(text string) { texts = append(texts, text) })
	return strings.Join(texts, "\n")
}

// answerText is the text field of each part of an answer in the provider's own
// format. A part's other fields, a tool call's arguments or a search result, are
// not the answer's text.
func answerText(content json.RawMessage) string {
	var text string
	if json.Unmarshal(content, &text) == nil {
		return text
	}
	var parts []struct {
		Text string `json:"text"`
	}
	_ = json.Unmarshal(content, &parts) // a part of another shape has no text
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
	return answerText(resp.Content)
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
			if t := answerText(item.Content); t != "" {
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
		if t := answerText(c.Content.Parts); t != "" {
			texts = append(texts, t)
		}
	}
	return strings.Join(texts, "\n")
}
