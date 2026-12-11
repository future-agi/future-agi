package gemini

import (
	"encoding/json"
	"fmt"
	"maps"
	"slices"
	"strings"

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
	view, _, err := req.canonicalInput()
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
	return view, nil
}

func inspectionRequest(body []byte) (*models.ChatCompletionRequest, []string, error) {
	var req geminiRequest
	if err := json.Unmarshal(body, &req); err != nil {
		return nil, nil, fmt.Errorf("gemini inbound: failed to parse request: %w", err)
	}
	view, drops, err := req.canonicalInput()
	if err != nil {
		return nil, nil, err
	}
	toolDrops, err := req.appendCanonicalTools(view)
	drops = append(drops, toolDrops...)
	if len(req.SafetySettings) > 0 {
		drops = append(drops, "safety_settings_unsupported")
	}
	if req.CachedContent != "" {
		drops = append(drops, "cached_content_unsupported")
	}
	return view, drops, err
}

func (req *geminiRequest) canonicalInput() (*models.ChatCompletionRequest, []string, error) {
	var drops []string
	out := &models.ChatCompletionRequest{}

	system, err := req.systemInstruction()
	if err != nil {
		return nil, nil, err
	}
	if err = req.foldProtoParts(); err != nil {
		return nil, nil, err
	}

	// ── 1. systemInstruction → role:"system" at index 0 ──────────────────────
	if system != nil {
		text := flattenPartsText(system.Parts)
		if text != "" {
			textBytes, _ := json.Marshal(text)
			out.Messages = append(out.Messages, models.Message{
				Role:    "system",
				Content: json.RawMessage(textBytes),
			})
		}
	}

	// ── 2. Pre-assign per-call IDs ────────────────────────────────────────────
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
	for _, content := range req.Contents {
		for _, part := range content.Parts {
			if part.FunctionCall != nil {
				name := part.FunctionCall.Name
				callIDsByName[name] = append(callIDsByName[name], models.NewToolCallID())
			}
		}
	}
	callCursor := make(map[string]int) // name → next unclaimed call index
	respCursor := make(map[string]int) // name → next unclaimed response index

	// ── 3. Convert contents[] ────────────────────────────────────────────────
	for _, content := range req.Contents {
		msgs, partDrops := translateContent(content, callIDsByName, callCursor, respCursor)
		drops = append(drops, partDrops...)
		out.Messages = append(out.Messages, msgs...)
	}

	// ── 4. generationConfig ──────────────────────────────────────────────────
	if cfg := req.GenerationConfig; cfg != nil {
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

// translateContent converts a single Gemini content object into one or more
// OpenAI messages. A "model" turn with functionCall parts yields an assistant
// message; functionResponse parts in a "user" turn each become role:"tool"
// messages.
func translateContent(
	content geminiContent,
	callIDsByName map[string][]string,
	callCursor map[string]int,
	respCursor map[string]int,
) ([]models.Message, []string) {
	var drops []string

	// Map Gemini role to OpenAI role.
	openAIRole := "user"
	if content.Role == "model" {
		openAIRole = "assistant"
	}

	// Separate parts by type.
	var textParts []string
	var toolCalls []models.ToolCall
	var toolMsgs []models.Message // role:"tool" messages from functionResponse parts

	for _, part := range content.Parts {
		switch {
		case part.Text != "":
			textParts = append(textParts, part.Text)

		case part.InlineData != nil:
			// → image_url data URI. OpenAI only accepts image_url parts on
			// user messages; if this part is on a "model" (assistant) turn,
			// drop it with a flag rather than leaking a literal sentinel into
			// the assistant text (OpenAI would either reject or silently
			// stringify the sentinel as text).
			if openAIRole != "user" {
				drops = append(drops, "inline_image_on_non_user_turn")
				continue
			}
			dataURL := fmt.Sprintf("data:%s;base64,%s", part.InlineData.MimeType, part.InlineData.Data)
			// Accumulate via the sentinel; the multipart content rebuild below
			// parses sentinels and emits image_url parts.
			textParts = append(textParts, "<<<image:"+dataURL+">>>")

		case part.FileData != nil:
			mime := part.FileData.MimeType
			if !isImageMimeType(mime) {
				drops = append(drops, "non_image_filedata_unsupported")
				continue
			}
			if openAIRole != "user" {
				drops = append(drops, "file_image_on_non_user_turn")
				continue
			}
			textParts = append(textParts, "<<<image:"+part.FileData.FileURI+">>>")

		case part.FunctionCall != nil:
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

		case part.FunctionResponse != nil:
			id := nextCallID(callIDsByName, respCursor, part.FunctionResponse.Name)
			respStr := responseToString(part.FunctionResponse.Response)
			contentBytes, _ := json.Marshal(respStr)
			toolMsgs = append(toolMsgs, models.Message{
				Role:       "tool",
				ToolCallID: id,
				Name:       part.FunctionResponse.Name,
				Content:    json.RawMessage(contentBytes),
			})
		}
	}

	// Build the primary message for this content turn.
	// Check for sentinel image parts and build multipart content if needed.
	var primaryMsg *models.Message

	hasImages := false
	for _, s := range textParts {
		if strings.HasPrefix(s, "<<<image:") {
			hasImages = true
			break
		}
	}

	if len(toolCalls) > 0 || len(textParts) > 0 {
		msg := models.Message{Role: openAIRole}

		if hasImages {
			// Build multipart content array.
			var contentParts []map[string]interface{}
			for _, s := range textParts {
				if strings.HasPrefix(s, "<<<image:") {
					rawURL := strings.TrimPrefix(strings.TrimSuffix(s, ">>>"), "<<<image:")
					contentParts = append(contentParts, map[string]interface{}{
						"type":      "image_url",
						"image_url": map[string]string{"url": rawURL},
					})
				} else {
					contentParts = append(contentParts, map[string]interface{}{
						"type": "text",
						"text": s,
					})
				}
			}
			contentBytes, _ := json.Marshal(contentParts)
			msg.Content = json.RawMessage(contentBytes)
		} else if len(textParts) > 0 {
			combined := strings.Join(textParts, "")
			contentBytes, _ := json.Marshal(combined)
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
