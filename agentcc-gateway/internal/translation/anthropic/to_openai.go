// Package anthropic — Anthropic Messages API request → OpenAI canonical.
package anthropic

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// RequestToCanonical converts a raw Anthropic Messages API request body into
// the gateway's canonical OpenAI ChatCompletionRequest.
//
// Translation highlights:
//   - system parameter (string or []TextBlockParam) → role:"system" message at index 0
//   - tool_result user blocks  → separate role:"tool" messages emitted before the user message
//   - tool_use assistant blocks → message.tool_calls[]
//   - base64 images            → data: URLs
//   - thinking config          → Extra["anthropic_thinking_config"]
//   - top_k                    → dropped, recorded in drops
//   - tool names > 64 chars    → truncated, mapping stored in Extra["tool_name_mapping"]
func (t *Translator) RequestToCanonical(body []byte) (*models.ChatCompletionRequest, []string, error) {
	var req MessagesRequest
	if err := json.Unmarshal(body, &req); err != nil {
		return nil, nil, fmt.Errorf("anthropic: unmarshal request: %w", err)
	}

	out := &models.ChatCompletionRequest{
		Model: req.Model,
		Extra: make(map[string]json.RawMessage),
	}

	var drops []string

	// ── Sampling params ────────────────────────────────────────────────────────
	out.Temperature = req.Temperature
	out.TopP = req.TopP
	if req.MaxTokens > 0 {
		mt := req.MaxTokens
		out.MaxTokens = &mt
	}
	if req.TopK != nil {
		drops = append(drops, "top_k_unsupported")
	}

	// ── stop_sequences → stop ──────────────────────────────────────────────────
	if len(req.StopSequences) > 0 {
		stopJSON, err := json.Marshal(req.StopSequences)
		if err != nil {
			return nil, nil, fmt.Errorf("anthropic: marshal stop_sequences: %w", err)
		}
		out.Stop = stopJSON
	}

	// ── Tools + tool name truncation ───────────────────────────────────────────
	toolNameMapping := map[string]string{} // short → original
	if len(req.Tools) > 0 {
		oaiTools := make([]models.Tool, 0, len(req.Tools))
		for _, at := range req.Tools {
			name := at.Name
			if len(name) > 64 {
				short := name[:64]
				toolNameMapping[short] = name
				name = short
			}
			oaiTools = append(oaiTools, models.Tool{
				Type:           "function",
				AllowedCallers: at.AllowedCallers,
				Function: models.ToolFunction{
					Name:        name,
					Description: at.Description,
					Parameters:  at.InputSchema,
					Strict:      at.Strict,
				},
			})
		}
		out.Tools = oaiTools
	}
	if len(toolNameMapping) > 0 {
		b, err := json.Marshal(toolNameMapping)
		if err != nil {
			return nil, nil, fmt.Errorf("anthropic: marshal tool_name_mapping: %w", err)
		}
		out.Extra["tool_name_mapping"] = b
	}

	// ── tool_choice translation ────────────────────────────────────────────────
	// Anthropic and OpenAI disagree on the wire shape:
	//   Anthropic: {"type":"auto"} | {"type":"any"} | {"type":"none"} |
	//              {"type":"tool","name":"foo"} (+ optional disable_parallel_tool_use)
	//   OpenAI:    "auto" | "none" | "required" |
	//              {"type":"function","function":{"name":"foo"}}
	if req.ToolChoice != nil {
		translated, tcDrops, err := translateAnthropicToolChoice(req.ToolChoice, toolNameMapping)
		if err != nil {
			return nil, nil, fmt.Errorf("anthropic: tool_choice: %w", err)
		}
		if translated != nil {
			out.ToolChoice = translated
		}
		drops = append(drops, tcDrops...)
		var policy struct {
			DisableParallelToolUse models.ToolChoiceBool `json:"disable_parallel_tool_use"`
		}
		if err := json.Unmarshal(req.ToolChoice, &policy); err != nil {
			return nil, nil, fmt.Errorf("anthropic: tool_choice: %w", err)
		}
		if bool(policy.DisableParallelToolUse) {
			falseValue := false
			out.ParallelToolCalls = &falseValue
		}
	}

	// ── thinking config ────────────────────────────────────────────────────────
	if IsGemini4Model(req.Model) {
		if level, ok := Gemini4ThinkingLevel(req.Thinking, req.OutputConfig); ok {
			levelJSON, err := json.Marshal(level)
			if err != nil {
				return nil, nil, fmt.Errorf("anthropic: marshal reasoning_effort: %w", err)
			}
			out.Extra["reasoning_effort"] = levelJSON
		}
	} else {
		if IsGemini3TextModel(req.Model) {
			if level, ok := Gemini3ThinkingLevel(req.OutputConfig); ok {
				levelJSON, err := json.Marshal(level)
				if err != nil {
					return nil, nil, fmt.Errorf("anthropic: marshal reasoning_effort: %w", err)
				}
				out.Extra["reasoning_effort"] = levelJSON
			}
		}
		if req.Thinking != nil {
			drops = append(drops, "thinking_unsupported")
		}
	}

	// ── Build messages slice ───────────────────────────────────────────────────
	var msgs []models.Message

	// System: flatten before all conversation turns.
	if req.System != nil {
		sysMsg, err := flattenSystem(req.System)
		if err != nil {
			return nil, nil, fmt.Errorf("anthropic: system param: %w", err)
		}
		msgs = append(msgs, sysMsg)
	}

	// Conversation turns.
	for _, am := range req.Messages {
		converted, err := convertMessage(am, toolNameMapping)
		if err != nil {
			return nil, nil, fmt.Errorf("anthropic: convert message role=%q: %w", am.Role, err)
		}
		msgs = append(msgs, converted...)
	}

	out.Messages = msgs
	if asksForCitations(req.Messages) {
		drops = append(drops, "citations_unsupported")
	}

	// Clean up Extra map if nothing was added.
	if len(out.Extra) == 0 {
		out.Extra = nil
	}

	return out, drops, nil
}

// flattenSystem converts the Anthropic system parameter (string or array of
// TextBlockParam) into a single role:"system" Message.
// cache_control annotations are passed through as OpenAI content-part metadata
// by encoding the full block array as JSON content (not just a bare string)
// when array form is used — downstream providers that don't understand it will
// just see the text parts.
func flattenSystem(raw json.RawMessage) (models.Message, error) {
	// Try plain string first.
	var s string
	if err := json.Unmarshal(raw, &s); err == nil {
		content, _ := json.Marshal(s)
		return models.Message{Role: "system", Content: content}, nil
	}

	// Try []TextBlockParam.
	var blocks []TextBlockParam
	if err := json.Unmarshal(raw, &blocks); err != nil {
		return models.Message{}, fmt.Errorf("system must be string or []TextBlockParam: %w", err)
	}

	// Build a plain text concatenation for the content field (safest for all
	// downstream providers). If there is exactly one block and no cache_control
	// we emit a bare string; otherwise we emit the full block array so that
	// cache_control metadata isn't lost for Claude-backed routes.
	if len(blocks) == 1 && blocks[0].CacheControl == nil {
		content, _ := json.Marshal(blocks[0].Text)
		return models.Message{Role: "system", Content: content}, nil
	}

	// Multiple blocks or cache_control present: keep the richer form.
	// We encode as an OpenAI-compatible content-parts array; text parts only
	// since system messages don't carry images.
	type textPart struct {
		Type         string        `json:"type"`
		Text         string        `json:"text"`
		CacheControl *CacheControl `json:"cache_control,omitempty"`
	}
	parts := make([]textPart, 0, len(blocks))
	for _, b := range blocks {
		parts = append(parts, textPart{
			Type:         "text",
			Text:         b.Text,
			CacheControl: b.CacheControl,
		})
	}
	content, err := json.Marshal(parts)
	if err != nil {
		return models.Message{}, err
	}
	return models.Message{Role: "system", Content: content}, nil
}

// convertMessage converts one Anthropic message into zero or more OpenAI
// messages. The toolNameMapping is used for any tool_result blocks whose
// function name needs to be truncated (lookup is by tool_use_id, not name,
// so no name substitution is needed here).
//
// Returns multiple messages when the Anthropic turn contains tool_result
// blocks, which must become separate role:"tool" messages emitted BEFORE
// the main user message.
func convertMessage(am AnthropicMsg, _ map[string]string) ([]models.Message, error) {
	// Fast path: content is a plain string.
	var plain string
	if err := json.Unmarshal(am.Content, &plain); err == nil {
		content, _ := json.Marshal(plain)
		return []models.Message{{Role: am.Role, Content: content}}, nil
	}

	// Content is an array of ContentBlock.
	var blocks []ContentBlock
	if err := json.Unmarshal(am.Content, &blocks); err != nil {
		return nil, fmt.Errorf("content must be string or []ContentBlock: %w", err)
	}

	switch am.Role {
	case "user":
		return convertUserMessage(blocks)
	case "assistant":
		return convertAssistantMessage(blocks)
	default:
		// Unknown role: pass through with plain text concatenation.
		text := extractText(blocks)
		content, _ := json.Marshal(text)
		return []models.Message{{Role: am.Role, Content: content}}, nil
	}
}

// convertUserMessage handles role:"user" turns. It:
//   - emits role:"tool" messages (one per unique tool_use_id) for tool_result blocks
//   - collects remaining blocks (text/image/inline documents) into the user message content parts
//
// Role:"tool" messages are emitted BEFORE the user message to satisfy OpenAI's
// expectation that tool results appear immediately after the assistant turn that
// requested them.
func convertUserMessage(blocks []ContentBlock) ([]models.Message, error) {
	// Separate tool_result blocks from regular content.
	toolResultsByID := map[string][]ContentBlock{}
	toolResultOrder := []string{} // preserve ordering
	var regularBlocks []ContentBlock

	for _, b := range blocks {
		if b.Type == "tool_result" {
			if _, seen := toolResultsByID[b.ToolUseID]; !seen {
				toolResultOrder = append(toolResultOrder, b.ToolUseID)
			}
			toolResultsByID[b.ToolUseID] = append(toolResultsByID[b.ToolUseID], b)
		} else {
			regularBlocks = append(regularBlocks, b)
		}
	}

	var msgs []models.Message

	// Emit role:"tool" messages first.
	for _, id := range toolResultOrder {
		results := toolResultsByID[id]
		toolMsg, err := buildToolMessage(id, results)
		if err != nil {
			return nil, fmt.Errorf("tool_result tool_use_id=%q: %w", id, err)
		}
		msgs = append(msgs, toolMsg)
	}

	// Emit the user message if there are non-tool blocks.
	if len(regularBlocks) > 0 {
		content, err := convertContentParts(regularBlocks)
		if err != nil {
			return nil, err
		}
		msgs = append(msgs, models.Message{Role: "user", Content: content})
	}

	return msgs, nil
}

// buildToolMessage creates a single role:"tool" Message for all tool_result
// blocks that share a tool_use_id. Multiple results are collapsed into one
// message with an array content body.
func buildToolMessage(toolUseID string, results []ContentBlock) (models.Message, error) {
	if len(results) == 1 {
		// Simple case: single tool result.
		content, err := toolResultContent(results[0])
		if err != nil {
			return models.Message{}, err
		}
		return models.Message{
			Role:       "tool",
			ToolCallID: toolUseID,
			Content:    content,
		}, nil
	}

	// Multiple results collapsed into one content string (concatenation).
	var sb strings.Builder
	for i, r := range results {
		if i > 0 {
			sb.WriteString("\n")
		}
		if r.Content != nil {
			var s string
			if err := json.Unmarshal(r.Content, &s); err == nil {
				sb.WriteString(s)
				continue
			}
		}
		if r.Text != "" {
			sb.WriteString(r.Text)
		}
	}
	content, _ := json.Marshal(sb.String())
	return models.Message{
		Role:       "tool",
		ToolCallID: toolUseID,
		Content:    content,
	}, nil
}

// toolResultContent extracts the OpenAI content from a single tool_result block.
func toolResultContent(b ContentBlock) (json.RawMessage, error) {
	if b.Content != nil {
		// content can be a string or an array of blocks.
		var s string
		if err := json.Unmarshal(b.Content, &s); err == nil {
			return json.Marshal(s)
		}
		// Array of nested blocks — extract text.
		var nested []ContentBlock
		if err := json.Unmarshal(b.Content, &nested); err == nil {
			return json.Marshal(extractText(nested))
		}
		// Fall through: return raw.
		return b.Content, nil
	}
	if b.Text != "" {
		return json.Marshal(b.Text)
	}
	empty, _ := json.Marshal("")
	return empty, nil
}

// convertAssistantMessage handles role:"assistant" turns. It:
//   - collects text blocks into message.content
//   - converts tool_use blocks into message.tool_calls
//   - skips thinking blocks (those are already in the response path)
func convertAssistantMessage(blocks []ContentBlock) ([]models.Message, error) {
	var textParts []string
	var toolCalls []models.ToolCall

	for _, b := range blocks {
		switch b.Type {
		case "text":
			if b.Text != "" {
				textParts = append(textParts, b.Text)
			}
		case "tool_use":
			args, err := toolUseArguments(b.Input)
			if err != nil {
				return nil, fmt.Errorf("tool_use id=%q: marshal arguments: %w", b.ID, err)
			}
			toolCalls = append(toolCalls, models.ToolCall{
				ID:   b.ID,
				Type: "function",
				Function: models.FunctionCall{
					Name:      b.Name,
					Arguments: args,
				},
			})
		case "thinking":
			// thinking blocks in assistant messages are carried forward via the
			// response path; skip silently in the request direction.
		}
	}

	text := strings.Join(textParts, "")
	var content json.RawMessage
	if text != "" {
		content, _ = json.Marshal(text)
	}

	msg := models.Message{
		Role:      "assistant",
		Content:   content,
		ToolCalls: toolCalls,
	}
	return []models.Message{msg}, nil
}

// toolUseArguments marshals the input JSON into a compact string form suitable
// for OpenAI's function.arguments field (which is a JSON-encoded string, not
// a raw object).
func toolUseArguments(input json.RawMessage) (string, error) {
	if input == nil || string(input) == "null" {
		return "{}", nil
	}
	// input is already valid JSON; compact and return as string.
	return string(input), nil
}

// oaiImageURL is the OpenAI image_url sub-object used in content parts.
type oaiImageURL struct {
	URL string `json:"url"`
}

// oaiImageURLPart is a vision content part for OpenAI.
type oaiImageURLPart struct {
	Type     string      `json:"type"`
	ImageURL oaiImageURL `json:"image_url"`
}

// oaiTextPart is a text content part for OpenAI.
type oaiTextPart struct {
	Type string `json:"type"`
	Text string `json:"text"`
}

// oaiFileObj is the file sub-object of an OpenAI file content part. FileData
// carries a data: URI with inline base64 bytes; Filename names the file, as
// OpenAI's file part expects alongside file_data.
type oaiFileObj struct {
	FileData string `json:"file_data,omitempty"`
	Filename string `json:"filename,omitempty"`
}

// oaiFilePart is a file content part for OpenAI.
type oaiFilePart struct {
	Type string     `json:"type"`
	File oaiFileObj `json:"file"`
}

// textDocument is the text of a text document, after its title and context when
// it has them.
func textDocument(b ContentBlock) string {
	var head string
	if b.Title != "" {
		head = "Title: " + b.Title + "\n"
	}
	if b.Context != "" {
		head += "Context: " + b.Context + "\n"
	}
	if head != "" {
		head += "\n"
	}
	return head + b.Source.Data
}

// asksForCitations reports whether a document in msgs turns citations on, which
// the OpenAI format has no field for.
func asksForCitations(msgs []AnthropicMsg) bool {
	for _, m := range msgs {
		if !bytes.Contains(m.Content, []byte(`"citations"`)) {
			continue
		}
		var blocks []struct {
			Type      string          `json:"type"`
			Citations json.RawMessage `json:"citations"`
		}
		if json.Unmarshal(m.Content, &blocks) != nil {
			continue
		}
		for _, b := range blocks {
			var c struct {
				Enabled bool `json:"enabled"`
			}
			if b.Type == "document" && json.Unmarshal(b.Citations, &c) == nil && c.Enabled {
				return true
			}
		}
	}
	return false
}

// convertContentParts converts a slice of non-tool_result ContentBlocks into
// an OpenAI content field. Returns a JSON string if there's only plain text;
// returns a JSON array of content parts when any multimodal part is present.
// Inline base64 document blocks map onto OpenAI file parts, and text documents
// onto text parts of their own. Documents with another source are left out: the
// Messages handler refuses them before translation.
func convertContentParts(blocks []ContentBlock) (json.RawMessage, error) {

	// Check if we have any multimodal blocks that this translator converts.
	hasMultimodal := false
	for _, b := range blocks {
		if b.Type == "image" || (b.Type == "document" && b.Source != nil && (b.Source.Type == "base64" || b.Source.Type == "text")) {
			hasMultimodal = true
			break
		}
	}

	if !hasMultimodal {
		// Plain text only — return a bare string.
		var sb strings.Builder
		for _, b := range blocks {
			if b.Type == "text" {
				sb.WriteString(b.Text)
			}
		}
		return json.Marshal(sb.String())
	}

	// Mixed content — return parts array.
	var parts []interface{}
	for _, b := range blocks {
		switch b.Type {
		case "text":
			if b.Text != "" {
				parts = append(parts, oaiTextPart{Type: "text", Text: b.Text})
			}
		case "image":
			if b.Source == nil {
				continue
			}
			url, err := imageSourceToURL(b.Source)
			if err != nil {
				return nil, err
			}
			parts = append(parts, oaiImageURLPart{
				Type:     "image_url",
				ImageURL: oaiImageURL{URL: url},
			})
		case "document":
			// Inline base64 documents become OpenAI file parts, with the bytes
			// in file_data as a data: URI.
			if b.Source == nil {
				continue
			}
			if b.Source.Type == "text" {
				if b.Source.Data != "" {
					parts = append(parts, oaiTextPart{Type: "text", Text: textDocument(b)})
				}
				continue
			}
			if b.Source.Type != "base64" {
				continue
			}
			filePart, err := documentSourceToFilePart(b.Source)
			if err != nil {
				return nil, err
			}
			parts = append(parts, filePart)
		}
	}
	return json.Marshal(parts)
}

// documentSourceToFilePart converts an inline base64 Anthropic document source
// into an OpenAI file content part: the bytes go in file_data as a data: URI
// whose media type defaults to application/pdf, the Anthropic document block's
// base64 type, and the part is named document.pdf for a PDF, document
// otherwise.
// allowedDocumentMediaType restricts inline base64 document media types to an
// explicit allowlist (normalized to lowercase) so parameter delimiters or
// unsupported types are never interpolated into a data: URI.
func allowedDocumentMediaType(raw string) (string, bool) {
	mt := strings.ToLower(strings.TrimSpace(raw))
	if mt == "" {
		return "application/pdf", true
	}
	switch mt {
	case "application/pdf", "text/plain", "image/png", "image/jpeg", "image/gif", "image/webp":
		return mt, true
	default:
		return "", false
	}
}

// validateStandardBase64 streams through base64.StdEncoding without allocating
// a decoded copy of the payload.
func validateStandardBase64(data string) error {
	if data == "" {
		return fmt.Errorf("empty base64 payload")
	}
	_, err := io.Copy(io.Discard, base64.NewDecoder(base64.StdEncoding, strings.NewReader(data)))
	return err
}

func documentSourceToFilePart(src *ImageSource) (oaiFilePart, error) {
	mediaType, ok := allowedDocumentMediaType(src.MediaType)
	if !ok {
		return oaiFilePart{}, fmt.Errorf("unsupported document media_type")
	}
	filename := "document"
	if mediaType == "application/pdf" {
		filename = "document.pdf"
	}
	if err := validateStandardBase64(src.Data); err != nil {
		return oaiFilePart{}, fmt.Errorf("document source data is not valid base64: %w", err)
	}
	return oaiFilePart{
		Type: "file",
		File: oaiFileObj{
			FileData: fmt.Sprintf("data:%s;base64,%s", mediaType, src.Data),
			Filename: filename,
		},
	}, nil
}

// imageSourceToURL converts an Anthropic ImageSource to an OpenAI image_url string.
// base64 sources become data: URIs; URL sources pass through unchanged.
func imageSourceToURL(src *ImageSource) (string, error) {
	switch src.Type {
	case "base64":
		mediaType := src.MediaType
		if mediaType == "" {
			mediaType = "image/jpeg"
		}
		// Validate that the data field is valid base64.
		if _, err := base64.StdEncoding.DecodeString(src.Data); err != nil {
			// Try URL-safe base64 before giving up.
			if _, err2 := base64.URLEncoding.DecodeString(src.Data); err2 != nil {
				return "", fmt.Errorf("image source base64 data is not valid base64: %w", err)
			}
		}
		return fmt.Sprintf("data:%s;base64,%s", mediaType, src.Data), nil
	case "url":
		return src.URL, nil
	default:
		return "", fmt.Errorf("unsupported image source type: %q", src.Type)
	}
}

// extractText concatenates the text from all text-type ContentBlocks.
func extractText(blocks []ContentBlock) string {
	var sb strings.Builder
	for _, b := range blocks {
		if b.Type == "text" {
			sb.WriteString(b.Text)
		}
	}
	return sb.String()
}

// translateAnthropicToolChoice converts an Anthropic tool_choice object into the
// OpenAI equivalent. Anthropic uses {"type":"auto|any|none|tool", "name":...};
// OpenAI uses the strings "auto"/"none"/"required" or a function-selector object.
//
// toolNameMapping maps truncated (short) → original; we invert it so a request
// that selects a tool by its original (long) name still maps to the truncated
// name that was actually sent to the upstream as a tool definition.
func translateAnthropicToolChoice(
	raw json.RawMessage,
	toolNameMapping map[string]string,
) (json.RawMessage, []string, error) {
	var obj struct {
		Type string `json:"type"`
		Name string `json:"name,omitempty"`
	}
	if err := json.Unmarshal(raw, &obj); err != nil {
		return nil, nil, fmt.Errorf("unmarshal: %w", err)
	}

	var drops []string

	switch obj.Type {
	case "auto":
		return json.RawMessage(`"auto"`), drops, nil
	case "none":
		return json.RawMessage(`"none"`), drops, nil
	case "any":
		return json.RawMessage(`"required"`), drops, nil
	case "tool":
		if obj.Name == "" {
			return nil, drops, fmt.Errorf("tool_choice type=tool requires name")
		}
		name := obj.Name
		// Invert short→original so selection by original name resolves back to
		// the truncated name actually forwarded to the upstream.
		for short, orig := range toolNameMapping {
			if orig == name {
				name = short
				break
			}
		}
		wrapped, err := json.Marshal(map[string]any{
			"type":     "function",
			"function": map[string]string{"name": name},
		})
		if err != nil {
			return nil, drops, err
		}
		return wrapped, drops, nil
	default:
		if string(raw) == "null" {
			return nil, nil, nil
		}
		return nil, nil, fmt.Errorf("unsupported tool_choice type")
	}
}

// IsGemini4Model reports whether model (with or without a provider prefix such
// as "gemini/" or "vertex_ai/") targets a Gemini 4 model.
func IsGemini4Model(model string) bool {
	bare := strings.TrimSpace(model)
	if idx := strings.LastIndex(bare, "/"); idx >= 0 {
		bare = bare[idx+1:]
	}
	return strings.HasPrefix(strings.ToLower(bare), "gemini-4-")
}

// IsGemini3TextModel reports whether model (with or without one or more
// provider prefixes) targets a Gemini 3 text model.
func IsGemini3TextModel(model string) bool {
	bare := strings.ToLower(strings.TrimSpace(model))
	if idx := strings.LastIndex(bare, "/"); idx >= 0 {
		bare = bare[idx+1:]
	}
	if !strings.HasPrefix(bare, "gemini-3-") && !strings.HasPrefix(bare, "gemini-3.") {
		return false
	}
	for _, excluded := range []string{"-image", "-tts", "-transcribe", "-live"} {
		if strings.Contains(bare, excluded) {
			return false
		}
	}
	return true
}

// Gemini3ThinkingLevel maps caller-provided output_config.effort for Gemini 3
// text models. Only "low" is forwarded so other callers stay unchanged.
func Gemini3ThinkingLevel(outputConfig *OutputConfig) (string, bool) {
	if outputConfig == nil {
		return "", false
	}
	if strings.ToLower(strings.TrimSpace(outputConfig.Effort)) == "low" {
		return "low", true
	}
	return "", false
}

// Gemini4ThinkingLevel maps caller-provided Anthropic thinking or
// output_config.effort settings to a Gemini 4 thinkingLevel
// ("minimal" | "low" | "medium" | "high"). Returns ("", false) when the caller
// did not specify a mappable level so the gateway never injects a default.
func Gemini4ThinkingLevel(thinking *ThinkingConfig, outputConfig *OutputConfig) (string, bool) {
	if outputConfig != nil {
		switch strings.ToLower(strings.TrimSpace(outputConfig.Effort)) {
		case "minimal", "low", "medium", "high":
			return strings.ToLower(strings.TrimSpace(outputConfig.Effort)), true
		case "max", "xhigh":
			return "high", true
		}
	}
	if thinking == nil {
		return "", false
	}
	switch strings.ToLower(strings.TrimSpace(thinking.Type)) {
	case "disabled":
		return "minimal", true
	case "enabled", "":
		if thinking.BudgetTokens <= 0 {
			return "", false
		}
		switch {
		case thinking.BudgetTokens <= 2048:
			return "low", true
		case thinking.BudgetTokens <= 8192:
			return "medium", true
		default:
			return "high", true
		}
	default:
		// e.g. "adaptive" without an explicit output_config.effort: do not inject.
		return "", false
	}
}

// SettleMessagesThinking reconciles Anthropic thinking and output_config.effort
// against targetModel after routing/alias resolution, returning updated drops
// and the caller intent needed to re-settle on later attempts.
func SettleMessagesThinking(body []byte, targetModel string, req *models.ChatCompletionRequest, drops []string) ([]string, models.MessagesThinkingIntent) {
	if req == nil {
		return drops, models.MessagesThinkingIntent{}
	}
	var parsed struct {
		Thinking     *ThinkingConfig `json:"thinking,omitempty"`
		OutputConfig *OutputConfig   `json:"output_config,omitempty"`
	}
	if err := json.Unmarshal(body, &parsed); err != nil {
		return drops, models.MessagesThinkingIntent{}
	}

	_, askedLow := Gemini3ThinkingLevel(parsed.OutputConfig)
	sentThinking := parsed.Thinking != nil
	var nonGemini3Level string

	switch {
	case IsGemini4Model(targetModel):
		if level, ok := Gemini4ThinkingLevel(parsed.Thinking, parsed.OutputConfig); ok {
			if levelJSON, err := json.Marshal(level); err == nil {
				if req.Extra == nil {
					req.Extra = make(map[string]json.RawMessage)
				}
				req.Extra["reasoning_effort"] = levelJSON
				drops = removeDrop(drops, "thinking_unsupported")
				nonGemini3Level = level
			}
		} else {
			clearReasoningEffort(req)
		}
	case IsGemini3TextModel(targetModel):
		if askedLow {
			if req.Extra == nil {
				req.Extra = make(map[string]json.RawMessage)
			}
			req.Extra["reasoning_effort"] = json.RawMessage(`"low"`)
		} else {
			clearReasoningEffort(req)
		}
		if sentThinking && !hasDrop(drops, "thinking_unsupported") {
			drops = append(drops, "thinking_unsupported")
		}
	default:
		clearReasoningEffort(req)
		if sentThinking && !hasDrop(drops, "thinking_unsupported") {
			drops = append(drops, "thinking_unsupported")
		}
	}

	intent := models.MessagesThinkingIntent{
		Active:               true,
		AskedLow:             askedLow,
		SentThinking:         sentThinking,
		NonGemini3Level:      nonGemini3Level,
		FirstHadThinkingDrop: hasDrop(drops, "thinking_unsupported"),
	}
	return drops, intent
}

// ApplyGemini4Thinking reconciles Anthropic thinking / output_config.effort
// against targetModel after routing/alias resolution.
func ApplyGemini4Thinking(body []byte, targetModel string, req *models.ChatCompletionRequest, drops []string) []string {
	drops, _ = SettleMessagesThinking(body, targetModel, req, drops)
	return drops
}

func clearReasoningEffort(req *models.ChatCompletionRequest) {
	if req.Extra == nil {
		return
	}
	delete(req.Extra, "reasoning_effort")
	if len(req.Extra) == 0 {
		req.Extra = nil
	}
}

func hasDrop(drops []string, target string) bool {
	for _, d := range drops {
		if d == target {
			return true
		}
	}
	return false
}

func removeDrop(drops []string, target string) []string {
	if len(drops) == 0 {
		return drops
	}
	out := drops[:0]
	for _, d := range drops {
		if d != target {
			out = append(out, d)
		}
	}
	if len(out) == 0 {
		return nil
	}
	return out
}
