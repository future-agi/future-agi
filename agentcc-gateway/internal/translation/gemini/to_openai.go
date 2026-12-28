package gemini

import (
	"bytes"
	"crypto/sha256"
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
		params, isJSONSchema, err := fn.rawParameters()
		if err != nil {
			return nil, fmt.Errorf("gemini inbound: parameters for %q: %w", fn.Name, err)
		}
		if params != nil {
			var boolSchema bool
			if !isJSONSchema || json.Unmarshal(params, &boolSchema) != nil {
				var schema map[string]json.RawMessage
				if json.Unmarshal(params, &schema) != nil || schema == nil {
					return nil, fmt.Errorf("gemini inbound: parameters for %q must be a schema object", fn.Name)
				}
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
	drops = append(drops, omittedFieldDrops(body)...)
	return view, drops, err
}

// emptyAnswer stands in a history for an answer of the model that was empty. Without it
// two messages of the user would follow each other, and some providers refuse that.
const emptyAnswer = "(empty answer)"

// noResult stands in a history for the result of a call that has none (answerOpenCalls).
const noResult = "(no result)"

// joinAnswers makes one content of the model's contents that follow each other: a chat of
// Google's SDKs keeps each event of a stream as a content of its own. Some providers
// want the turns to alternate, and others count tokens for each message. An answer whose
// whole text is blank has no text then: Anthropic and Bedrock refuse a blank one, now and
// in every later request of the chat.
func joinAnswers(contents []geminiContent) []geminiContent {
	joined := make([]geminiContent, 0, len(contents))
	for i, content := range contents {
		if i > 0 && content.Role == "model" && contents[i-1].Role == "model" {
			last := &joined[len(joined)-1]
			last.Parts = append(last.Parts, content.Parts...)
			continue
		}
		joined = append(joined, content)
	}
	for i, content := range joined {
		if content.Role != "model" || len(content.Parts) == 0 || i+1 == len(joined) || strings.TrimSpace(flattenPartsText(content.Parts)) != "" {
			continue
		}
		var rest []geminiPart
		for _, part := range content.Parts {
			if part.Text = ""; part != (geminiPart{}) {
				rest = append(rest, part)
			}
		}
		if len(rest) == 0 {
			rest = []geminiPart{{Text: emptyAnswer}}
		}
		joined[i].Parts = rest
	}
	return joined
}

// answerOpenCalls gives each call that has no result in the history a short one, right
// behind its answer. Older SDKs of Google keep a call and drop its result, when the answer
// to the result ended in an event with an empty text. The providers refuse a call without
// a result, now and in every later request of the chat. A call at the end stays open.
func answerOpenCalls(messages []models.Message) []models.Message {
	answered := map[string]bool{}
	for _, m := range messages {
		if m.Role == "tool" {
			answered[m.ToolCallID] = true
		}
	}
	quoted := func(text string) json.RawMessage { raw, _ := json.Marshal(text); return raw }
	out := make([]models.Message, 0, len(messages))
	for i := 0; i < len(messages); {
		calls := messages[i].ToolCalls
		out = append(out, messages[i])
		i++
		results := i
		for ; len(calls) > 0 && i < len(messages) && messages[i].Role == "tool"; i++ {
			out = append(out, messages[i])
		}
		if i == results && i == len(messages) {
			break
		}
		given := len(out)
		for _, call := range calls {
			if !answered[call.ID] {
				out = append(out, models.Message{Role: "tool", ToolCallID: call.ID, Name: call.Function.Name, Content: quoted(noResult)})
			}
		}
		if len(out) > given && i == results && messages[i].Role == "user" {
			// The answer to the result is lost too. Some providers have the result in a
			// message of the user, and want the turns to alternate.
			out = append(out, models.Message{Role: "assistant", Content: quoted(emptyAnswer)})
		}
	}
	return out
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

	if !nativeInspect {
		req.Contents = joinAnswers(req.Contents)
	}

	// ── 1. Pre-assign per-call IDs ────────────────────────────────────────────
	// OpenAI canonical requires a unique tool_call_id per call, and a Gemini client
	// need not give its calls an id. See callIDs for how a response finds its call.
	ids := newCallIDs()
	var collectCallIDs func(parts []geminiPart)
	collectCallIDs = func(parts []geminiPart) {
		for _, part := range parts {
			if part.FunctionCall != nil {
				ids.add(part.FunctionCall)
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
	countTogether(req.Contents)

	// ── 2. systemInstruction → role:"system" at index 0 ──────────────────────
	if system != nil {
		if nativeInspect {
			msgs, _ := translateContent(*system, "system", true, ids)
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
	for i, content := range req.Contents {
		if i == 0 || content.Role != "model" || req.Contents[i-1].Role != "model" {
			ids.turn++ // contents of the model that follow each other are one turn
		}
		if content.Role == "model" {
			ids.answer = ids.turn
		}
		msgs, partDrops := translateContent(content, "", nativeInspect, ids)
		drops = append(drops, partDrops...)
		out.Messages = append(out.Messages, msgs...)
	}
	if !nativeInspect {
		out.Messages = answerOpenCalls(out.Messages)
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
			if schema := cfg.answerSchema(); len(schema) > 0 {
				// json_schema variant: wrap schema into OpenAI's json_schema format
				// OpenAI requires a json_schema name; Gemini has none to give.
				// Neither API has a mark for OpenAI's strict rules, which refuse a
				// schema whose objects are open.
				schemaWrapper, _ := json.Marshal(map[string]json.RawMessage{
					"name":   json.RawMessage(`"response"`),
					"schema": schema,
					"strict": json.RawMessage("false"),
				})
				out.ResponseFormat = &models.ResponseFormat{
					Type:       "json_schema",
					JSONSchema: json.RawMessage(schemaWrapper),
				}
				out.FormatBefore = cfg.formatBefore()
			} else {
				out.ResponseFormat = &models.ResponseFormat{Type: "json_object"}
				out.FormatBefore = out.ResponseFormat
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
		// The response format holds one of the two, and responseSchema rewritten.
		// Google gets both as they were sent, so what is not carried word for word
		// is looked at as it was sent.
		var carried json.RawMessage
		if view.ResponseFormat != nil && len(view.ResponseFormat.JSONSchema) > 0 {
			carried = cfg.answerSchema()
		}
		if len(cfg.ResponseSchema) > 0 && !bytes.Equal(carried, cfg.ResponseSchema) {
			setExtra("gemini_response_schema", cfg.ResponseSchema)
		}
		if len(cfg.ResponseJSONSchema) > 0 && !bytes.Equal(carried, cfg.ResponseJSONSchema) {
			setExtra("gemini_response_json_schema", cfg.ResponseJSONSchema)
		}
	}

	var topLevel map[string]json.RawMessage
	if json.Unmarshal(rawBody, &topLevel) == nil {
		attachResidualNativeFields(topLevel, setExtra)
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

// attachResidualNativeFields retains unprojected subfields inside known
// top-level Gemini objects so input guardrails can inspect every forwarded
// field without duplicating binary inlineData payloads.
func attachResidualNativeFields(topLevel map[string]json.RawMessage, setExtra func(string, json.RawMessage)) {
	// 1. generationConfig / generation_config residual subfields.
	for _, key := range []string{"generationConfig", "generation_config"} {
		raw, ok := topLevel[key]
		if !ok || len(raw) == 0 {
			continue
		}
		var cfg map[string]json.RawMessage
		if json.Unmarshal(raw, &cfg) != nil {
			continue
		}
		for _, projected := range []string{
			"temperature", "topP", "top_p", "topK", "top_k",
			"maxOutputTokens", "max_output_tokens",
			"candidateCount", "candidate_count",
			"stopSequences", "stop_sequences",
			"responseSchema", "response_schema",
			"responseJsonSchema", "response_json_schema",
		} {
			delete(cfg, projected)
		}
		if len(cfg) > 0 {
			if b, err := json.Marshal(cfg); err == nil {
				setExtra("gemini_generation_config_extra", b)
			}
		}
	}

	// 2. toolConfig / tool_config residual subfields.
	for _, key := range []string{"toolConfig", "tool_config"} {
		raw, ok := topLevel[key]
		if !ok || len(raw) == 0 {
			continue
		}
		var tc map[string]json.RawMessage
		if json.Unmarshal(raw, &tc) != nil {
			continue
		}
		for _, fcKey := range []string{"functionCallingConfig", "function_calling_config"} {
			fcRaw, ok := tc[fcKey]
			if !ok {
				continue
			}
			var fc map[string]json.RawMessage
			if json.Unmarshal(fcRaw, &fc) != nil {
				continue
			}
			delete(fc, "allowedFunctionNames")
			delete(fc, "allowed_function_names")
			if len(fc) == 0 {
				delete(tc, fcKey)
			} else if b, err := json.Marshal(fc); err == nil {
				tc[fcKey] = b
			}
		}
		if len(tc) > 0 {
			if b, err := json.Marshal(tc); err == nil {
				setExtra("gemini_tool_config_extra", b)
			}
		}
	}

	// 3. tools[].functionDeclarations[] residual subfields (e.g. response, responseJsonSchema, behavior).
	if toolsRaw, ok := topLevel["tools"]; ok && len(toolsRaw) > 0 {
		var toolEntries []map[string]json.RawMessage
		if json.Unmarshal(toolsRaw, &toolEntries) == nil {
			var residualDecls []map[string]json.RawMessage
			for _, entry := range toolEntries {
				for _, declKey := range []string{"functionDeclarations", "function_declarations"} {
					declsRaw, ok := entry[declKey]
					if !ok {
						continue
					}
					var decls []map[string]json.RawMessage
					if json.Unmarshal(declsRaw, &decls) != nil {
						continue
					}
					for _, d := range decls {
						for _, projected := range []string{
							"name", "description", "parameters",
							"parametersJsonSchema", "parameters_json_schema",
						} {
							delete(d, projected)
						}
						if len(d) > 0 {
							residualDecls = append(residualDecls, d)
						}
					}
				}
			}
			if len(residualDecls) > 0 {
				if b, err := json.Marshal(residualDecls); err == nil {
					setExtra("gemini_function_declarations_extra", b)
				}
			}
		}
	}

	// 4. Residual fields of contents[] and systemInstruction (every key besides
	// parts, and a role other than "user" or "model"), and of their parts[].
	var contentExtras []map[string]json.RawMessage
	var partExtras []map[string]json.RawMessage
	var collectContentParts func(rawContent json.RawMessage, depth int)
	var collectPartsArray func(rawParts json.RawMessage, depth int)
	collectPartsArray = func(rawParts json.RawMessage, depth int) {
		if len(rawParts) == 0 || depth > maxPartNestingDepth {
			return
		}
		var parts []map[string]json.RawMessage
		if json.Unmarshal(rawParts, &parts) != nil {
			return
		}
		for _, part := range parts {
			delete(part, "text")
			stripProjectedNested := func(keys []string, projected []string, recurseParts bool) {
				for _, k := range keys {
					subRaw, ok := part[k]
					if !ok {
						continue
					}
					var sub map[string]json.RawMessage
					if json.Unmarshal(subRaw, &sub) != nil {
						continue
					}
					if recurseParts {
						if nestedParts, ok := sub["parts"]; ok {
							collectPartsArray(nestedParts, depth+1)
						}
					}
					for _, p := range projected {
						delete(sub, p)
					}
					if len(sub) == 0 {
						delete(part, k)
					} else if b, err := json.Marshal(sub); err == nil {
						part[k] = b
					}
				}
			}
			stripProjectedNested([]string{"executableCode", "executable_code"}, []string{"code"}, false)
			stripProjectedNested([]string{"codeExecutionResult", "code_execution_result"}, []string{"output"}, false)
			stripProjectedNested([]string{"inlineData", "inline_data"}, []string{"mimeType", "mime_type", "data"}, false)
			stripProjectedNested([]string{"fileData", "file_data"}, []string{"mimeType", "mime_type", "fileUri", "file_uri"}, false)
			stripProjectedNested([]string{"functionCall", "function_call"}, []string{"name", "args"}, false)
			stripProjectedNested([]string{"functionResponse", "function_response"}, []string{"name", "response", "parts"}, true)
			if len(part) > 0 {
				partExtras = append(partExtras, part)
			}
		}
	}
	collectContentParts = func(rawContent json.RawMessage, depth int) {
		if len(rawContent) == 0 || depth > maxPartNestingDepth {
			return
		}
		var c map[string]json.RawMessage
		if json.Unmarshal(rawContent, &c) != nil {
			return
		}
		if rawParts, ok := c["parts"]; ok {
			collectPartsArray(rawParts, depth)
		}
		delete(c, "parts")
		var role string
		if json.Unmarshal(c["role"], &role) == nil && (role == "user" || role == "model") {
			delete(c, "role")
		}
		if len(c) > 0 {
			contentExtras = append(contentExtras, c)
		}
	}
	for _, sysKey := range []string{"systemInstruction", "system_instruction"} {
		if rawSys, ok := topLevel[sysKey]; ok {
			collectContentParts(rawSys, 0)
		}
	}
	if rawContents, ok := topLevel["contents"]; ok {
		var contents []json.RawMessage
		if json.Unmarshal(rawContents, &contents) == nil {
			for _, rc := range contents {
				collectContentParts(rc, 0)
			}
		}
	}
	if len(contentExtras) > 0 {
		if b, err := json.Marshal(contentExtras); err == nil {
			setExtra("gemini_content_extras", b)
		}
	}
	if len(partExtras) > 0 {
		if b, err := json.Marshal(partExtras); err == nil {
			setExtra("gemini_part_extras", b)
		}
	}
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
	ids *callIDs,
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
			id := ids.next(part.FunctionCall)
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
			id := ids.answered(part.FunctionResponse)
			respStr := responseToString(part.FunctionResponse.Response)
			contentBytes, _ := json.Marshal(respStr)
			result := models.Message{
				Role:       "tool",
				ToolCallID: id,
				Name:       part.FunctionResponse.Name,
				Content:    json.RawMessage(contentBytes),
				IsError:    responseIsError(part.FunctionResponse.Response),
			}
			if !nativeInspect && len(part.FunctionResponse.Parts) > 0 {
				var mediaDrops []string
				result.Content, mediaDrops = resultWithMedia(respStr, part.FunctionResponse.Parts)
				drops = append(drops, mediaDrops...)
			}
			toolMsgs = append(toolMsgs, result)
			if nativeInspect && len(part.FunctionResponse.Parts) > 0 {
				nested, _ := translateContent(geminiContent{Parts: part.FunctionResponse.Parts}, "tool", true, ids)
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

// deterministicToolCallID derives a stable, OpenAI-compatible tool_call_id
// from the function name and its position in the request so identical Gemini
// requests translate to identical canonical messages (allowing response-cache
// hits while keeping repeated calls to the same function distinct).
func deterministicToolCallID(name string, seq int) string {
	sum := sha256.Sum256([]byte(fmt.Sprintf("%d:%s", seq, name)))
	return fmt.Sprintf("call_%x", sum[:12])
}

// callIDs gives each function call of a request its tool call id, and each function
// response the id of the call it answers. A response with an id answers a call of its
// function before it that the client gave the same id. Servers use an id again, in a later
// turn or for two calls of one turn. Then the responses with this id that come before the
// next call with it answer as many open calls, those of the latest turns, in the order of
// the calls. Any other response answers the first call of its function that is still open. One
// without an id looks first in the answer of the model right before it, when that has an
// open call for each such response that comes: an older call can have lost its response.
// A call that a later response names is taken only when there is no other, and never by a
// response that has an id itself. A response before its call finds none.
type callIDs struct {
	byName    map[string]*namedCalls
	given     map[givenID][]*turnCalls // of all functions, for a response without a name
	responses map[string]int           // responses of each function so far
	seq       int
	turn      int
	answer    int // the turn of the latest answer of the model
	// batches are the calls for the responses with this key that still come
	// (geminiFuncResponse.together).
	batches map[responseKey][]*assignedCall
}

// responseKey is what a response says about its call.
type responseKey struct {
	name string
	id   givenID
}

// namedCalls are the calls of one function, in their order.
type namedCalls struct {
	calls      []*assignedCall
	translated int                      // how many of them were translated so far
	latest     int                      // the first call of latestTurn that can be open
	latestFree int                      // the same without those that a later response names
	free       int                      // the first such call of all turns
	latestTurn int                      // the turn of the call that was translated last
	latestOpen int                      // how many calls of latestTurn are open
	open       int                      // all calls before this one have their response
	given      map[givenID][]*turnCalls // the translated ones, by the id that the client gave
}

type assignedCall struct {
	id       string
	of       *namedCalls
	turn     int // 0 until it is translated
	answered bool
	named    bool // geminiFunctionCall.named
}

// firstOpen is the first open call of those that are translated, from from on, or nil.
// With free it is one that no later response names. from is moved to it.
func (n *namedCalls) firstOpen(from *int, free bool) *assignedCall {
	for ; *from < n.translated; *from++ {
		if call := n.calls[*from]; !call.answered && !(free && call.named) {
			return call
		}
	}
	return nil
}

func (call *assignedCall) answer() string {
	call.answered = true
	if call.turn == call.of.latestTurn {
		call.of.latestOpen--
	}
	return call.id
}

// turnCalls are the calls of one turn that have the same given id.
type turnCalls struct {
	turn  int
	calls []*assignedCall
}

func newCallIDs() *callIDs {
	return &callIDs{byName: map[string]*namedCalls{}, given: map[givenID][]*turnCalls{}, responses: map[string]int{}, batches: map[responseKey][]*assignedCall{}}
}

// countTogether tells each response how many responses that say the same come from it on,
// itself included, before the next call with this id, or without one of this function. And
// it tells each call whether a response comes that says its id.
func countTogether(contents []geminiContent) {
	counts := map[responseKey]int{}
	var count func(parts []geminiPart)
	count = func(parts []geminiPart) {
		for _, part := range slices.Backward(parts) {
			if response := part.FunctionResponse; response != nil {
				count(response.Parts)
				key := responseKey{response.Name, response.ID}
				counts[key]++
				response.together = counts[key]
			}
			if call := part.FunctionCall; call != nil {
				call.named = call.ID != "" && (counts[responseKey{call.Name, call.ID}] > 0 || counts[responseKey{"", call.ID}] > 0)
				delete(counts, responseKey{call.Name, ""})
				delete(counts, responseKey{call.Name, call.ID})
				delete(counts, responseKey{"", call.ID})
			}
		}
	}
	for _, content := range slices.Backward(contents) {
		count(content.Parts)
	}
}

func (c *callIDs) add(call *geminiFunctionCall) {
	named := c.byName[call.Name]
	if named == nil {
		named = &namedCalls{given: map[givenID][]*turnCalls{}}
		c.byName[call.Name] = named
	}
	named.calls = append(named.calls, &assignedCall{id: deterministicToolCallID(call.Name, c.seq), of: named})
	c.seq++
}

// next returns the id of call, the next one of its function.
func (c *callIDs) next(call *geminiFunctionCall) string {
	named := c.byName[call.Name]
	if named == nil || named.translated >= len(named.calls) {
		return deterministicToolCallID("orphan_"+call.Name, c.seq)
	}
	assigned := named.calls[named.translated]
	if named.latestTurn != c.turn {
		named.latest, named.latestFree, named.latestTurn, named.latestOpen = named.translated, named.translated, c.turn, 0
	}
	assigned.turn, assigned.named = c.turn, call.named
	named.translated++
	named.latestOpen++
	if call.ID != "" {
		for _, given := range []map[givenID][]*turnCalls{c.given, named.given} {
			turns := given[call.ID]
			if len(turns) == 0 || turns[len(turns)-1].turn != c.turn {
				turns = append(turns, &turnCalls{turn: c.turn})
				given[call.ID] = turns
			}
			last := turns[len(turns)-1]
			last.calls = append(last.calls, assigned)
		}
	}
	return assigned.id
}

// answered returns the id of the call that response answers, and one of its own when
// there is no such call.
func (c *callIDs) answered(response *geminiFuncResponse) string {
	n := c.responses[response.Name]
	c.responses[response.Name]++
	given, named := c.given, c.byName[response.Name]
	if named != nil {
		given = named.given
	}
	if response.ID != "" && (named != nil || response.Name == "") {
		key := responseKey{response.Name, response.ID}
		calls, begun := c.batches[key]
		if !begun {
			calls = latestOpen(given, response.ID, response.together)
		}
		for len(calls) > 0 && calls[0].answered {
			calls = calls[1:]
		}
		var call *assignedCall
		if len(calls) > 0 {
			call, calls = calls[0], calls[1:]
		}
		if c.batches[key] = calls; response.together <= 1 {
			delete(c.batches, key)
		}
		if call != nil {
			return call.answer()
		}
	}
	if named != nil {
		inLatest := response.ID == "" && named.latestTurn == c.answer && response.together <= named.latestOpen
		if call := named.firstOpen(&named.latestFree, true); inLatest && call != nil {
			return call.answer()
		}
		if call := named.firstOpen(&named.free, true); call != nil {
			return call.answer()
		}
		if call := named.firstOpen(&named.latest, false); inLatest && call != nil {
			return call.answer()
		}
		if call := named.firstOpen(&named.open, false); response.ID == "" && call != nil {
			return call.answer()
		}
	}
	return deterministicToolCallID("orphan_"+response.Name, n)
}

// latestOpen takes up to n calls with the given id that have no response yet, those of the
// latest turns, and of the last turn that it needs the first ones. They are in the order in
// which they were made. It drops the calls that it passes, so all responses of a request
// together look at each call once.
func latestOpen(given map[givenID][]*turnCalls, id givenID, n int) []*assignedCall {
	turns := given[id]
	var taken [][]*assignedCall // the latest turn first
	for len(turns) > 0 && n > 0 {
		last := turns[len(turns)-1]
		var open []*assignedCall
		for len(last.calls) > 0 && n > 0 {
			if call := last.calls[0]; !call.answered {
				open = append(open, call)
				n--
			}
			last.calls = last.calls[1:]
		}
		taken = append(taken, open)
		if len(last.calls) == 0 {
			turns = turns[:len(turns)-1]
		}
	}
	given[id] = turns
	slices.Reverse(taken)
	return slices.Concat(taken...)
}

// flattenPartsText concatenates the Text fields of all parts.
func flattenPartsText(parts []geminiPart) string {
	var sb strings.Builder
	for _, p := range parts {
		sb.WriteString(p.Text)
	}
	return sb.String()
}

// responseIsError reports whether a functionResponse.response tells of a failed
// call: with an "error" that says something, and nothing else that does. Any other key
// can hold the output, and a tool that worked often has an empty "error" beside it.
// https://ai.google.dev/api/caching#FunctionResponse
func responseIsError(raw json.RawMessage) bool {
	var response map[string]any
	if json.Unmarshal(raw, &response) != nil || !says(response["error"]) {
		return false
	}
	delete(response, "error")
	return !says(response)
}

// says is false for a value that is null, false, 0 or empty, or holds only such ones.
func says(value any) bool {
	switch v := value.(type) {
	case string:
		return strings.TrimSpace(v) != ""
	case float64:
		return v != 0
	case bool:
		return v
	case []any:
		return slices.ContainsFunc(v, says)
	case map[string]any:
		for _, field := range v {
			if says(field) {
				return true
			}
		}
	}
	return false
}

// resultWithMedia is the content of a tool message with the pictures that the
// functionResponse carries beside its text, and a drop for each other file.
func resultWithMedia(text string, files []geminiPart) (json.RawMessage, []string) {
	var parts []map[string]any
	if text != "" {
		parts = append(parts, map[string]any{"type": "text", "text": text})
	}
	pictures := false
	var drops []string
	for _, file := range files {
		var mimeType, url string
		switch {
		case file.InlineData != nil:
			mimeType = file.InlineData.MimeType
			url = fmt.Sprintf("data:%s;base64,%s", mimeType, file.InlineData.Data)
		case file.FileData != nil:
			mimeType, url = file.FileData.MimeType, file.FileData.FileURI
		default:
			continue
		}
		if !isImageMimeType(mimeType) {
			drops = append(drops, "function_response_file_unsupported")
			continue
		}
		parts, pictures = append(parts, map[string]any{"type": "image_url", "image_url": map[string]string{"url": url}}), true
	}
	if !pictures {
		content, _ := json.Marshal(text)
		return content, drops
	}
	content, _ := json.Marshal(parts)
	return content, drops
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

// maxInlineInspectDecodedBytes caps non-text inlineData base64 decoding during
// guardrail inspection so oversized binary payloads cannot trigger unbounded allocation.
const maxInlineInspectDecodedBytes = 1 << 20

// maxInlineTextInspectDecodedBytes bounds chunked decoding for text-bearing
// inlineData payloads so large text documents remain inspectable end-to-end.
const maxInlineTextInspectDecodedBytes = 10 << 20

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
	case "iso-8859-1", "latin1", "latin-1", "windows-1252", "cp1252":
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
	case "utf-32", "utf-32le", "utf-32be":
		decoded, ok := decodeUTF32(b, charset)
		if !ok || !isPrintableUTF8([]byte(decoded)) {
			return "", false
		}
		return decoded, true
	default:
		return "", false
	}
}

func decodeUTF32(b []byte, charset string) (string, bool) {
	bigEndian := charset == "utf-32be"
	if len(b) >= 4 {
		if b[0] == 0x00 && b[1] == 0x00 && b[2] == 0xFE && b[3] == 0xFF {
			bigEndian = true
			b = b[4:]
		} else if b[0] == 0xFF && b[1] == 0xFE && b[2] == 0x00 && b[3] == 0x00 {
			bigEndian = false
			b = b[4:]
		}
	}
	if len(b) == 0 || len(b)%4 != 0 {
		return "", false
	}
	var sb strings.Builder
	sb.Grow(len(b) / 4)
	for i := 0; i < len(b); i += 4 {
		var v uint32
		if bigEndian {
			v = binary.BigEndian.Uint32(b[i:])
		} else {
			v = binary.LittleEndian.Uint32(b[i:])
		}
		r := rune(v)
		if !utf8.ValidRune(r) {
			return "", false
		}
		sb.WriteRune(r)
	}
	return sb.String(), true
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
		textMime := isTextInlineMime(d.MimeType)
		charset := mimeCharset(d.MimeType)
		capBytes := maxInlineInspectDecodedBytes
		if textMime {
			capBytes = maxInlineTextInspectDecodedBytes
		}
		decoded, truncated, err := decodeBase64Capped(d.Data, capBytes)
		if err == nil {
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
			} else if textMime || charset != "" {
				// Text-declared payloads that contain control bytes or an
				// unlisted charset remain text-inspectable via printable runs
				// rather than falling back to opaque base64 alone.
				if extracted := extractPrintableText(decoded, charset); extracted != "" {
					pieces = append(pieces, extracted)
				}
			}
		} else if !truncated && isPrintableUTF8([]byte(d.Data)) {
			pieces = append(pieces, d.Data)
			printable = true
		}
	}
	return strings.Join(pieces, "\n"), printable
}

// extractPrintableText recovers printable text from a text-declared byte slice
// that contains control characters or an unlisted charset, normalizing
// non-whitespace control bytes to spaces so tokens remain inspectable.
func extractPrintableText(b []byte, charset string) string {
	if len(b) == 0 {
		return ""
	}
	var src string
	switch charset {
	case "utf-16", "utf-16le", "utf-16be":
		if decoded, ok := decodeUTF16(b, charset); ok {
			src = decoded
		}
	case "utf-32", "utf-32le", "utf-32be":
		if decoded, ok := decodeUTF32(b, charset); ok {
			src = decoded
		}
	}
	if src == "" {
		if utf8.Valid(b) {
			src = string(b)
		} else {
			var raw strings.Builder
			raw.Grow(len(b))
			for _, c := range b {
				if c == '\n' || c == '\r' || c == '\t' || (c >= 0x20 && c < 0x7f) {
					raw.WriteByte(c)
				} else {
					raw.WriteByte(' ')
				}
			}
			return strings.TrimSpace(raw.String())
		}
	}
	var sb strings.Builder
	sb.Grow(len(src))
	hasVisible := false
	for _, r := range src {
		if r == '\n' || r == '\r' || r == '\t' {
			sb.WriteRune(r)
			continue
		}
		if unicode.IsControl(r) {
			sb.WriteByte(' ')
			continue
		}
		if !unicode.IsSpace(r) {
			hasVisible = true
		}
		sb.WriteRune(r)
	}
	if !hasVisible {
		return ""
	}
	return sb.String()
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
