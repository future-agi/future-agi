package gemini

import (
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"maps"
	"slices"
	"strings"
	"unicode"
	"unicode/utf16"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// RequestToCanonical parses a Gemini generateContent / streamGenerateContent
// request body and returns an equivalent OpenAI ChatCompletionRequest.
//
// Drops (non-fatal omissions) are returned as a string slice — the caller
// logs them into rc.Metadata["translation_drops"].
func (t *Translator) RequestToCanonical(body []byte) (*models.ChatCompletionRequest, []string, error) {
	view, drops, err := inspectionRequest(body)
	if err != nil {
		return nil, nil, err // never translate a partial request
	}
	return view, drops, nil
}

// NativeInspectionRequest is the inspection view of a body that is forwarded as
// sent. Nothing in it is converted for another provider: each declared function
// keeps its name, description and parameter schema as written, so a valid
// native field the conversion does not list cannot refuse the request. An error
// means the body is malformed and must not be dispatched.
func NativeInspectionRequest(body []byte) (*models.ChatCompletionRequest, error) {
	var req geminiRequest
	if err := json.Unmarshal(body, &req); err != nil {
		return nil, fmt.Errorf("gemini inbound: failed to parse request: %w", err)
	}
	view, _, err := req.canonicalInput(true)
	if err != nil {
		return nil, err
	}
	decls, _, err := req.functionDeclarations()
	if err != nil {
		return nil, err
	}
	for _, fn := range decls {
		params, _, err := fn.rawParameters()
		if err != nil {
			return nil, fmt.Errorf("gemini inbound: parameters for %q: %w", fn.Name, err)
		}
		if params != nil {
			var schema map[string]json.RawMessage
			if json.Unmarshal(params, &schema) != nil || schema == nil {
				return nil, fmt.Errorf("gemini inbound: parameters for %q must be a schema object", fn.Name)
			}
		}
		view.Tools = append(view.Tools, models.Tool{
			Type: "function",
			Function: models.ToolFunction{
				Name:        fn.Name,
				Description: fn.Description,
				Parameters:  params,
			},
		})
	}
	if err := req.attachNativeExtras(view, body); err != nil {
		return nil, err
	}
	return view, nil
}

func inspectionRequest(body []byte) (*models.ChatCompletionRequest, []string, error) {
	var req geminiRequest
	if err := json.Unmarshal(body, &req); err != nil {
		return nil, nil, fmt.Errorf("gemini inbound: failed to parse request: %w", err)
	}
	view, drops, err := req.canonicalInput(false)
	if err != nil {
		return nil, nil, err
	}
	toolDrops, err := req.appendCanonicalTools(view)
	drops = append(drops, toolDrops...)
	safety, safetyErr := req.safetySettings()
	if safetyErr != nil {
		return nil, nil, safetyErr
	}
	if len(safety) > 0 {
		drops = append(drops, "safety_settings_unsupported")
	}
	cached, cachedErr := req.cachedContent()
	if cachedErr != nil {
		return nil, nil, cachedErr
	}
	if cached != "" {
		drops = append(drops, "cached_content_unsupported")
	}
	return view, drops, err
}

func (req *geminiRequest) canonicalInput(nativeInspect bool) (*models.ChatCompletionRequest, []string, error) {
	var drops []string
	out := &models.ChatCompletionRequest{}

	system, err := req.systemInstruction()
	if err != nil {
		return nil, nil, err
	}
	if err = req.foldProtoParts(system); err != nil {
		return nil, nil, err
	}

	// ── 1. Pre-assign per-call IDs ────────────────────────────────────────────
	// Gemini's functionCall/functionResponse parts carry only a name — no
	// correlation ID. OpenAI canonical requires a unique tool_call_id per call.
	// If the model calls the same function twice, keying a map by name collapses
	// the pair into a single ID (both calls get the same id, both responses
	// bind to it) and the conversation becomes ambiguous downstream.
	//
	// Pre-assign IDs in call-order, grouped by name. Translation then consumes
	// calls and responses in order via per-name cursors: the Nth functionCall
	// for a given name pairs with the Nth functionResponse for that name.
	callIDsByName := make(map[string][]string)
	var collectCallIDs func(parts []geminiPart)
	collectCallIDs = func(parts []geminiPart) {
		for _, part := range parts {
			if part.FunctionCall != nil {
				name := part.FunctionCall.Name
				callIDsByName[name] = append(callIDsByName[name], models.NewToolCallID())
			}
			if part.FunctionResponse != nil && len(part.FunctionResponse.Parts) > 0 {
				collectCallIDs(part.FunctionResponse.Parts)
			}
		}
	}
	if nativeInspect && system != nil {
		collectCallIDs(system.Parts)
	}
	for _, content := range req.Contents {
		collectCallIDs(content.Parts)
	}
	callCursor := make(map[string]int) // name → next unclaimed call index
	respCursor := make(map[string]int) // name → next unclaimed response index

	// ── 2. systemInstruction → role:"system" at index 0 ──────────────────────
	if system != nil {
		if nativeInspect {
			msgs, _ := translateContent(*system, "system", true, callIDsByName, callCursor, respCursor)
			out.Messages = append(out.Messages, msgs...)
		} else {
			text := flattenPartsText(system.Parts)
			if text != "" {
				textBytes, _ := json.Marshal(text)
				out.Messages = append(out.Messages, models.Message{
					Role:    "system",
					Content: json.RawMessage(textBytes),
				})
			}
		}
	}

	// ── 3. Convert contents[] ────────────────────────────────────────────────
	for _, content := range req.Contents {
		msgs, partDrops := translateContent(content, "", nativeInspect, callIDsByName, callCursor, respCursor)
		drops = append(drops, partDrops...)
		out.Messages = append(out.Messages, msgs...)
	}

	// ── 4. generationConfig ──────────────────────────────────────────────────
	cfg, err := req.generationConfig()
	if err != nil {
		return nil, nil, err
	}
	if cfg != nil {
		out.Temperature = cfg.Temperature
		out.TopP = cfg.TopP

		if cfg.TopK != nil {
			drops = append(drops, "top_k_unsupported")
		}
		if cfg.MaxOutputTokens != nil {
			out.MaxTokens = cfg.MaxOutputTokens
		}
		if cfg.CandidateCount != nil {
			out.N = cfg.CandidateCount
		}
		if len(cfg.StopSequences) > 0 {
			stopBytes, _ := json.Marshal(cfg.StopSequences)
			out.Stop = json.RawMessage(stopBytes)
		}
		if len(cfg.ResponseModalities) > 0 {
			drops = append(drops, "response_modalities_unsupported")
		}
		// responseMimeType="application/json" → ResponseFormat
		if cfg.ResponseMimeType == "application/json" {
			if len(cfg.ResponseSchema) > 0 {
				// json_schema variant: wrap schema into OpenAI's json_schema format
				// OpenAI requires a json_schema name; Gemini has none to give.
				schemaWrapper, _ := json.Marshal(map[string]json.RawMessage{
					"name":   json.RawMessage(`"response"`),
					"schema": cfg.ResponseSchema,
				})
				out.ResponseFormat = &models.ResponseFormat{
					Type:       "json_schema",
					JSONSchema: json.RawMessage(schemaWrapper),
				}
			} else {
				out.ResponseFormat = &models.ResponseFormat{Type: "json_object"}
			}
		}
	}

	return out, drops, nil
}

// attachNativeExtras places non-canonical Gemini request fields that are
// forwarded as sent onto view.Extra so input guardrails can inspect them
// without altering the canonical message shape.
func (req *geminiRequest) attachNativeExtras(view *models.ChatCompletionRequest, rawBody []byte) error {
	setExtra := func(key string, raw json.RawMessage) {
		if view.Extra == nil {
			view.Extra = make(map[string]json.RawMessage)
		}
		view.Extra[key] = raw
	}

	fc, err := req.functionCallingConfig()
	if err != nil {
		return err
	}
	if fc != nil && len(fc.AllowedFunctionNames) > 0 {
		if raw, err := json.Marshal(fc.AllowedFunctionNames); err == nil {
			setExtra("gemini_allowed_functions", raw)
		}
	}

	var nonFunctionTools []map[string]json.RawMessage
	for _, entry := range req.Tools {
		extra := make(map[string]json.RawMessage)
		for key, val := range entry {
			if key == "functionDeclarations" || key == "function_declarations" {
				continue
			}
			extra[key] = val
		}
		if len(extra) > 0 {
			nonFunctionTools = append(nonFunctionTools, extra)
		}
	}
	if len(nonFunctionTools) > 0 {
		if raw, err := json.Marshal(nonFunctionTools); err == nil {
			setExtra("gemini_tools", raw)
		}
	}

	safety, err := req.safetySettings()
	if err != nil {
		return err
	}
	if len(safety) > 0 {
		if raw, err := json.Marshal(safety); err == nil {
			setExtra("gemini_safety_settings", raw)
		}
	}

	cached, err := req.cachedContent()
	if err != nil {
		return err
	}
	if cached != "" {
		if raw, err := json.Marshal(cached); err == nil {
			setExtra("gemini_cached_content", raw)
		}
	}

	cfg, err := req.generationConfig()
	if err != nil {
		return err
	}
	if cfg != nil {
		if len(cfg.ResponseSchema) > 0 && (view.ResponseFormat == nil || len(view.ResponseFormat.JSONSchema) == 0) {
			setExtra("gemini_response_schema", cfg.ResponseSchema)
		}
		if len(cfg.ResponseJSONSchema) > 0 {
			setExtra("gemini_response_json_schema", cfg.ResponseJSONSchema)
		}
	}

	var topLevel map[string]json.RawMessage
	if json.Unmarshal(rawBody, &topLevel) == nil {
		for _, known := range []string{
			"contents",
			"systemInstruction", "system_instruction",
			"generationConfig", "generation_config",
			"tools",
			"toolConfig", "tool_config",
			"safetySettings", "safety_settings",
			"cachedContent", "cached_content",
		} {
			delete(topLevel, known)
		}
		if len(topLevel) > 0 {
			if raw, err := json.Marshal(topLevel); err == nil {
				setExtra("gemini_extra_fields", raw)
			}
		}
	}
	return nil
}

// functionDeclarations reads the declared functions out of tools[], with a
// drop for each entry Gemini runs itself.
func (req *geminiRequest) functionDeclarations() ([]geminiFuncDecl, []string, error) {
	var decls []geminiFuncDecl
	var drops []string
	for _, entry := range req.Tools {
		var raw json.RawMessage
		for _, key := range slices.Sorted(maps.Keys(entry)) {
			switch {
			case key == "functionDeclarations" || key == "function_declarations":
				if raw != nil {
					return nil, nil, fmt.Errorf("gemini inbound: duplicate functionDeclarations")
				}
				raw = entry[key]
			case models.IsBuiltinCapability(key):
				drops = append(drops, models.CanonicalCapability(key)+"_unsupported")
			default:
				// Drop names become HTTP headers: never echo an unknown key.
				drops = append(drops, "server_tool_unsupported")
			}
		}
		if raw == nil {
			continue
		}
		var entryDecls []geminiFuncDecl
		if err := json.Unmarshal(raw, &entryDecls); err != nil {
			return nil, nil, fmt.Errorf("gemini inbound: invalid function declarations: %w", err)
		}
		decls = append(decls, entryDecls...)
	}
	return decls, drops, nil
}

func (req *geminiRequest) appendCanonicalTools(out *models.ChatCompletionRequest) ([]string, error) {
	// ── 5. tools[] ───────────────────────────────────────────────────────────
	decls, drops, err := req.functionDeclarations()
	if err != nil {
		return nil, err
	}
	for _, fn := range decls {
		params, err := fn.canonicalParameters()
		if err != nil {
			return nil, fmt.Errorf("gemini inbound: parameters for %q: %w", fn.Name, err)
		}
		out.Tools = append(out.Tools, models.Tool{
			Type: "function",
			Function: models.ToolFunction{
				Name:        fn.Name,
				Description: fn.Description,
				Parameters:  params,
			},
		})
	}

	// ── 6. toolConfig → tool_choice ──────────────────────────────────────────
	// Keep allowedFunctionNames as a restriction, not a translation drop. Every
	// provider can then either enforce the canonical subset or refuse it.
	fc, err := req.functionCallingConfig()
	if err != nil {
		return nil, err
	}
	if fc != nil {
		switch fc.Mode {
		case "NONE":
			out.ToolChoice = json.RawMessage(`"none"`)
		case "ANY", "AUTO", "VALIDATED", "MODE_UNSPECIFIED", "":
			mode := "auto"
			if fc.Mode == "ANY" {
				mode = "required"
			}
			// VALIDATED is AUTO with every function schema enforced.
			if fc.Mode == "VALIDATED" {
				strict := true
				for i := range out.Tools {
					fn := &out.Tools[i].Function
					if len(fn.Parameters) == 0 {
						// Gemini omits parameters for zero-argument functions. A
						// strict destination needs a schema that admits only {}.
						fn.Parameters = json.RawMessage(`{"type":"object","properties":{},"additionalProperties":false}`)
					} else {
						var schema map[string]json.RawMessage
						if json.Unmarshal(fn.Parameters, &schema) != nil || len(schema) == 0 {
							return nil, fmt.Errorf("gemini inbound: VALIDATED function %q needs a nonempty parameter schema", fn.Name)
						}
					}
					fn.Strict = &strict
				}
			}
			if len(fc.AllowedFunctionNames) == 0 {
				out.ToolChoice, _ = json.Marshal(mode)
				break
			}
			tools := make([]map[string]string, 0, len(fc.AllowedFunctionNames))
			for _, name := range fc.AllowedFunctionNames {
				tools = append(tools, map[string]string{"type": "function", "name": name})
			}
			out.ToolChoice, _ = json.Marshal(map[string]any{
				"type":          "allowed_tools",
				"allowed_tools": map[string]any{"mode": mode, "tools": tools},
			})
			choice, err := models.ParseAllowedToolsChoice(out.ToolChoice)
			if err != nil {
				return nil, fmt.Errorf("gemini inbound: %w", err)
			}
			if _, err := choice.Filter(out.Tools); err != nil {
				return nil, fmt.Errorf("gemini inbound: %w", err)
			}
		default:
			return nil, fmt.Errorf("gemini inbound: unsupported function calling mode %q", fc.Mode)
		}
	}

	return drops, nil
}

// contentPart keeps literal text separate from image URLs so caller text
// beginning with any sentinel-like prefix stays text rather than becoming
// an image_url part.
type contentPart struct {
	text     string
	imageURL string
	isImage  bool
}

// translateContent converts a single Gemini content object into one or more
// OpenAI messages. A "model" turn with functionCall parts yields an assistant
// message; functionResponse parts in a "user" turn each become role:"tool"
// messages. When nativeInspect is true, every part that reaches the native
// provider is projected for guardrail inspection rather than dropped.
func translateContent(
	content geminiContent,
	roleOverride string,
	nativeInspect bool,
	callIDsByName map[string][]string,
	callCursor map[string]int,
	respCursor map[string]int,
) ([]models.Message, []string) {
	var drops []string

	// Map Gemini role to OpenAI role.
	openAIRole := roleOverride
	if openAIRole == "" {
		openAIRole = "user"
		if content.Role == "model" {
			openAIRole = "assistant"
		}
	}

	// Separate parts by type. Inspect every populated field on a part rather
	// than stopping at the first match.
	var contentParts []contentPart
	var toolCalls []models.ToolCall
	var toolMsgs []models.Message // role:"tool" messages from functionResponse parts

	for _, part := range content.Parts {
		if part.Text != "" {
			contentParts = append(contentParts, contentPart{text: part.Text})
		}

		if part.InlineData != nil {
			if nativeInspect {
				inlineText, printable := inlineDataInspectText(part.InlineData)
				if inlineText != "" {
					contentParts = append(contentParts, contentPart{text: inlineText})
				}
				if inlineText == "" || !printable {
					dataURL := fmt.Sprintf("data:%s;base64,%s", part.InlineData.MimeType, part.InlineData.Data)
					contentParts = append(contentParts, contentPart{imageURL: dataURL, isImage: true})
				}
			} else if openAIRole != "user" {
				// OpenAI only accepts image_url parts on user messages.
				drops = append(drops, "inline_image_on_non_user_turn")
			} else {
				dataURL := fmt.Sprintf("data:%s;base64,%s", part.InlineData.MimeType, part.InlineData.Data)
				contentParts = append(contentParts, contentPart{imageURL: dataURL, isImage: true})
			}
		}

		if part.FileData != nil {
			if nativeInspect {
				if part.FileData.FileURI != "" {
					contentParts = append(contentParts, contentPart{text: part.FileData.FileURI})
				}
				if params := mimeTypeParams(part.FileData.MimeType); params != "" {
					contentParts = append(contentParts, contentPart{text: params})
				}
			} else if !isImageMimeType(part.FileData.MimeType) {
				drops = append(drops, "non_image_filedata_unsupported")
			} else if openAIRole != "user" {
				drops = append(drops, "file_image_on_non_user_turn")
			} else {
				contentParts = append(contentParts, contentPart{imageURL: part.FileData.FileURI, isImage: true})
			}
		}

		if part.ExecutableCode != nil {
			if nativeInspect {
				if part.ExecutableCode.Code != "" {
					contentParts = append(contentParts, contentPart{text: part.ExecutableCode.Code})
				}
			} else {
				drops = append(drops, "executable_code_unsupported")
			}
		}

		if part.CodeExecutionResult != nil {
			if nativeInspect {
				if part.CodeExecutionResult.Output != "" {
					contentParts = append(contentParts, contentPart{text: part.CodeExecutionResult.Output})
				}
			} else {
				drops = append(drops, "code_execution_result_unsupported")
			}
		}

		if part.FunctionCall != nil {
			name := part.FunctionCall.Name
			id := nextCallID(callIDsByName, callCursor, name)
			args := string(part.FunctionCall.Args)
			if args == "" || args == "null" {
				args = "{}"
			}
			toolCalls = append(toolCalls, models.ToolCall{
				ID:   id,
				Type: "function",
				Function: models.FunctionCall{
					Name:      name,
					Arguments: args,
				},
			})
		}

		if part.FunctionResponse != nil {
			id := nextCallID(callIDsByName, respCursor, part.FunctionResponse.Name)
			respStr := responseToString(part.FunctionResponse.Response)
			contentBytes, _ := json.Marshal(respStr)
			toolMsgs = append(toolMsgs, models.Message{
				Role:       "tool",
				ToolCallID: id,
				Name:       part.FunctionResponse.Name,
				Content:    json.RawMessage(contentBytes),
			})
			if nativeInspect && len(part.FunctionResponse.Parts) > 0 {
				nested, _ := translateContent(geminiContent{Parts: part.FunctionResponse.Parts}, "tool", true, callIDsByName, callCursor, respCursor)
				toolMsgs = append(toolMsgs, nested...)
			}
		}
	}

	// Build the primary message for this content turn.
	var primaryMsg *models.Message

	hasImages := false
	for _, p := range contentParts {
		if p.isImage {
			hasImages = true
			break
		}
	}

	if len(toolCalls) > 0 || len(contentParts) > 0 {
		msg := models.Message{Role: openAIRole}

		if hasImages || (nativeInspect && len(contentParts) > 1) {
			encoded := make([]map[string]interface{}, 0, len(contentParts))
			var textRun strings.Builder
			textRunCount := 0
			flushTextRun := func() {
				if nativeInspect && textRunCount >= 2 {
					encoded = append(encoded, map[string]interface{}{
						"type": "text",
						"text": textRun.String(),
					})
				}
				textRun.Reset()
				textRunCount = 0
			}
			for _, p := range contentParts {
				if p.isImage {
					flushTextRun()
					encoded = append(encoded, map[string]interface{}{
						"type":      "image_url",
						"image_url": map[string]string{"url": p.imageURL},
					})
				} else {
					encoded = append(encoded, map[string]interface{}{
						"type": "text",
						"text": p.text,
					})
					if nativeInspect {
						textRun.WriteString(p.text)
						textRunCount++
					}
				}
			}
			flushTextRun()
			contentBytes, _ := json.Marshal(encoded)
			msg.Content = json.RawMessage(contentBytes)
		} else if len(contentParts) > 0 {
			var sb strings.Builder
			for _, p := range contentParts {
				sb.WriteString(p.text)
			}
			contentBytes, _ := json.Marshal(sb.String())
			msg.Content = json.RawMessage(contentBytes)
		}

		if len(toolCalls) > 0 {
			msg.ToolCalls = toolCalls
		}
		primaryMsg = &msg
	}

	var result []models.Message
	// functionResponse parts → prepend role:"tool" messages (they occur before
	// whatever else is in this turn, which in Gemini is always a "user" turn
	// containing function results).
	result = append(result, toolMsgs...)
	if primaryMsg != nil && (len(primaryMsg.ToolCalls) > 0 || primaryMsg.Content != nil) {
		result = append(result, *primaryMsg)
	}

	return result, drops
}

// ── helpers ──────────────────────────────────────────────────────────────────

// nextCallID returns the next unclaimed call ID for the given function name,
// advancing the cursor. Falls back to a fresh ID if the pre-computed list is
// exhausted (defensive: a functionResponse without a matching functionCall).
func nextCallID(callIDsByName map[string][]string, cursor map[string]int, name string) string {
	idx := cursor[name]
	if ids, ok := callIDsByName[name]; ok && idx < len(ids) {
		cursor[name] = idx + 1
		return ids[idx]
	}
	return models.NewToolCallID()
}

// flattenPartsText concatenates the Text fields of all parts.
func flattenPartsText(parts []geminiPart) string {
	var sb strings.Builder
	for _, p := range parts {
		sb.WriteString(p.Text)
	}
	return sb.String()
}

// responseToString converts a Gemini functionResponse.response to a string.
// If it's already a plain JSON string, unwrap it. Otherwise, JSON-encode it.
func responseToString(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	var s string
	if err := json.Unmarshal(raw, &s); err == nil {
		return s
	}
	return string(raw)
}

// isImageMimeType returns true for image/* MIME types.
func isImageMimeType(mime string) bool {
	return strings.HasPrefix(strings.ToLower(mime), "image/")
}

// mimeTypeParams returns any trimmed parameter section after ';' in a MIME type.
func mimeTypeParams(mime string) string {
	_, params, ok := strings.Cut(mime, ";")
	if !ok {
		return ""
	}
	return strings.TrimSpace(params)
}

// isTextInlineMime reports whether mime names a text-bearing media type whose
// base64 payload Gemini reads as text.
func isTextInlineMime(mime string) bool {
	mediaType, _, _ := strings.Cut(mime, ";")
	mediaType = strings.ToLower(strings.TrimSpace(mediaType))
	if strings.HasPrefix(mediaType, "text/") {
		return true
	}
	if strings.HasSuffix(mediaType, "+json") || strings.HasSuffix(mediaType, "+xml") {
		return true
	}
	switch mediaType {
	case "application/json", "application/xml", "application/javascript",
		"application/ecmascript", "application/yaml", "application/x-yaml",
		"application/csv", "application/sql", "application/graphql",
		"application/x-sh", "application/x-www-form-urlencoded":
		return true
	}
	return false
}

// maxInlineInspectDecodedBytes caps inlineData base64 decoding during
// guardrail inspection so oversized payloads cannot trigger unbounded allocation.
const maxInlineInspectDecodedBytes = 1 << 20

// mimeCharset extracts a lowercased charset parameter from a MIME type string.
func mimeCharset(mime string) string {
	params := mimeTypeParams(mime)
	for _, seg := range strings.Split(params, ";") {
		k, v, ok := strings.Cut(seg, "=")
		if !ok {
			continue
		}
		if strings.EqualFold(strings.TrimSpace(k), "charset") {
			v = strings.TrimSpace(v)
			v = strings.Trim(v, `"'`)
			return strings.ToLower(v)
		}
	}
	return ""
}

// decodeInlineBytesByCharset decodes text bytes according to charset when
// supported (UTF-8/ASCII, UTF-16/LE/BE, ISO-8859-1/Latin-1). Unknown charsets
// or unprintable payloads return ("", false) so the caller treats them as
// unsupported binary data.
func decodeInlineBytesByCharset(b []byte, charset string) (string, bool) {
	if len(b) == 0 {
		return "", false
	}
	switch charset {
	case "", "utf-8", "utf8", "us-ascii", "ascii":
		if isPrintableUTF8(b) {
			return string(b), true
		}
		return "", false
	case "utf-16", "utf-16le", "utf-16be":
		decoded, ok := decodeUTF16(b, charset)
		if !ok || !isPrintableUTF8([]byte(decoded)) {
			return "", false
		}
		return decoded, true
	case "iso-8859-1", "latin1", "latin-1":
		var sb strings.Builder
		sb.Grow(len(b))
		for _, c := range b {
			sb.WriteRune(rune(c))
		}
		decoded := sb.String()
		if !isPrintableUTF8([]byte(decoded)) {
			return "", false
		}
		return decoded, true
	default:
		return "", false
	}
}

func decodeUTF16(b []byte, charset string) (string, bool) {
	bigEndian := charset == "utf-16be"
	if len(b) >= 2 {
		if b[0] == 0xFE && b[1] == 0xFF {
			bigEndian = true
			b = b[2:]
		} else if b[0] == 0xFF && b[1] == 0xFE {
			bigEndian = false
			b = b[2:]
		}
	}
	if len(b) == 0 || len(b)%2 != 0 {
		return "", false
	}
	u16 := make([]uint16, len(b)/2)
	for i := range u16 {
		if bigEndian {
			u16[i] = binary.BigEndian.Uint16(b[2*i:])
		} else {
			u16[i] = binary.LittleEndian.Uint16(b[2*i:])
		}
	}
	return string(utf16.Decode(u16)), true
}

// inlineDataInspectText extracts inspectable text from an inlineData part.
// The second result is true only for a complete, printable payload.
func inlineDataInspectText(d *geminiInlineData) (string, bool) {
	if d == nil {
		return "", false
	}
	var pieces []string
	if params := mimeTypeParams(d.MimeType); params != "" {
		pieces = append(pieces, params)
	}
	printable := false
	if d.Data != "" {
		decoded, truncated, err := decodeBase64Capped(d.Data, maxInlineInspectDecodedBytes)
		if err == nil {
			charset := ""
			if isTextInlineMime(d.MimeType) {
				charset = mimeCharset(d.MimeType)
			}
			text, ok := decodeInlineBytesByCharset(decoded, charset)
			// A charset label can give printable UTF-8 bytes a different
			// meaning. Preserve both readings, without duplicating equal text.
			if charset != "" && string(decoded) != text && isPrintableUTF8(decoded) {
				pieces = append(pieces, string(decoded))
			}
			if ok {
				pieces = append(pieces, text)
				// Keep the usual unsupported-data fallback for a partial read.
				printable = !truncated
			}
		} else if !truncated && isPrintableUTF8([]byte(d.Data)) {
			pieces = append(pieces, d.Data)
			printable = true
		}
	}
	return strings.Join(pieces, "\n"), printable
}

// decodeBase64Capped decodes standard or URL-safe base64 (padded or unpadded)
// in a single pass. A successful prefix decode still reports truncation.
func decodeBase64Capped(raw string, maxBytes int) (decoded []byte, truncated bool, err error) {
	s := strings.TrimSpace(raw)
	if strings.ContainsAny(s, "\r\n") {
		s = strings.NewReplacer("\r", "", "\n", "").Replace(s)
	}
	if maxBytes > 0 {
		// Padding contributes no decoded bytes. The raw encoding length
		// includes the final one or two bytes of a partial quantum.
		limit := base64.RawStdEncoding.EncodedLen(maxBytes)
		unpadded := strings.TrimSuffix(strings.TrimSuffix(s, "="), "=")
		if len(unpadded) > limit {
			s = s[:limit]
			truncated = true
		}
	}
	isURL := strings.ContainsAny(s, "-_")
	hasPad := strings.HasSuffix(s, "=")
	var enc *base64.Encoding
	switch {
	case isURL && hasPad:
		enc = base64.URLEncoding
	case isURL:
		enc = base64.RawURLEncoding
	case hasPad:
		enc = base64.StdEncoding
	default:
		enc = base64.RawStdEncoding
	}
	decoded, err = enc.DecodeString(s)
	return decoded, truncated, err
}

// isPrintableUTF8 reports whether b is non-empty valid UTF-8 with no control
// characters other than tab, newline, and carriage return.
func isPrintableUTF8(b []byte) bool {
	if len(b) == 0 || !utf8.Valid(b) {
		return false
	}
	for _, r := range string(b) {
		if r == '\n' || r == '\r' || r == '\t' {
			continue
		}
		if unicode.IsControl(r) {
			return false
		}
	}
	return true
}
