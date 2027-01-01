package responses

import (
	"bytes"
	"encoding/json"
	"fmt"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// RequestToCanonical translates an OpenAI Responses API request body into a
// canonical ChatCompletionRequest. Unsupported server-state or built-in server
// tool features fail loud with typed *models.APIError.
func (t *Translator) RequestToCanonical(body []byte) (*models.ChatCompletionRequest, []string, error) {
	trimmed := bytes.TrimSpace(body)
	if len(trimmed) == 0 || trimmed[0] != '{' {
		return nil, nil, models.ErrBadRequest("invalid_json", "request body must be a JSON object")
	}

	var req responsesRequest
	if err := json.Unmarshal(trimmed, &req); err != nil {
		return nil, nil, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+models.DescribeJSONError(err))
	}

	// Fail-loud checks for unsupported stateful / server-side Responses features.
	if req.Background != nil && *req.Background {
		return nil, nil, models.ErrBadRequest("background_not_supported", "background=true is not supported when translating /v1/responses to a non-native provider")
	}
	if strings.TrimSpace(req.PreviousResponseID) != "" {
		return nil, nil, models.ErrBadRequest(
			"unsupported_responses_feature",
			"previous_response_id is not supported when translating /v1/responses to a non-native provider; send the full conversation input",
		)
	}
	if hasNonNullValue(req.Conversation) {
		return nil, nil, models.ErrBadRequest(
			"unsupported_responses_feature",
			"conversation is not supported when translating /v1/responses to a non-native provider; send the full conversation input",
		)
	}
	if hasNonNullValue(req.Prompt) {
		return nil, nil, models.ErrBadRequest(
			"unsupported_responses_feature",
			"prompt templates are not supported when translating /v1/responses to a non-native provider",
		)
	}

	var messages []models.Message
	if strings.TrimSpace(req.Instructions) != "" {
		content, _ := json.Marshal(req.Instructions)
		messages = append(messages, models.Message{
			Role:    "system",
			Content: content,
		})
	}

	inputMsgs, err := translateInput(req.Input)
	if err != nil {
		return nil, nil, err
	}
	messages = append(messages, inputMsgs...)

	tools, err := translateTools(req.Tools)
	if err != nil {
		return nil, nil, err
	}

	toolChoice, err := translateToolChoice(req.ToolChoice)
	if err != nil {
		return nil, nil, err
	}

	respFormat, err := translateTextFormat(req.Text)
	if err != nil {
		return nil, nil, err
	}

	out := &models.ChatCompletionRequest{
		Model:               req.Model,
		Messages:            messages,
		Stream:              req.Stream,
		Temperature:         req.Temperature,
		TopP:                req.TopP,
		MaxCompletionTokens: req.MaxOutputTokens,
		Tools:               tools,
		ToolChoice:          toolChoice,
		ParallelToolCalls:   req.ParallelToolCalls,
		ResponseFormat:      respFormat,
		FormatBefore:        respFormat,
		User:                req.User,
	}

	// Copy only managed-allowlist-safe extras onto canonicalReq.Extra.
	if req.Reasoning != nil && strings.TrimSpace(req.Reasoning.Effort) != "" {
		if out.Extra == nil {
			out.Extra = make(map[string]json.RawMessage)
		}
		effortJSON, _ := json.Marshal(strings.TrimSpace(req.Reasoning.Effort))
		out.Extra["reasoning_effort"] = effortJSON
	}
	if hasNonNullValue(req.Metadata) {
		if out.Extra == nil {
			out.Extra = make(map[string]json.RawMessage)
		}
		out.Extra["metadata"] = append(json.RawMessage(nil), bytes.TrimSpace(req.Metadata)...)
	}

	// Record dropped OpenAI-specific fields for observability (never copy
	// service_tier, prompt_cache_key, or safety_identifier onto canonicalReq).
	var drops []string
	if hasNonNullValue(req.ServiceTier) {
		drops = append(drops, "service_tier")
	}
	if strings.TrimSpace(req.PromptCacheKey) != "" {
		drops = append(drops, "prompt_cache_key")
	}
	if strings.TrimSpace(req.SafetyIdentifier) != "" {
		drops = append(drops, "safety_identifier")
	}
	if hasNonNullValue(req.Truncation) {
		drops = append(drops, "truncation")
	}
	if hasNonNullValue(req.Include) {
		drops = append(drops, "include")
	}
	if req.TopLogprobs != nil {
		drops = append(drops, "top_logprobs")
	}
	if req.MaxToolCalls != nil {
		drops = append(drops, "max_tool_calls")
	}
	if req.Text != nil && strings.TrimSpace(req.Text.Verbosity) != "" {
		drops = append(drops, "text.verbosity")
	}
	if req.Reasoning != nil && strings.TrimSpace(req.Reasoning.Summary) != "" {
		drops = append(drops, "reasoning.summary")
	}

	return out, drops, nil
}

func hasNonNullValue(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) || bytes.Equal(trimmed, []byte(`""`)) {
		return false
	}
	return true
}

func translateInput(raw json.RawMessage) ([]models.Message, error) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return nil, nil
	}

	// String input → single user message.
	if trimmed[0] == '"' {
		var s string
		if err := json.Unmarshal(trimmed, &s); err != nil {
			return nil, models.ErrBadRequest("invalid_input", "invalid string input: "+err.Error())
		}
		content, _ := json.Marshal(s)
		return []models.Message{{Role: "user", Content: content}}, nil
	}

	if trimmed[0] != '[' {
		return nil, models.ErrBadRequest("invalid_input", "input must be a string or an array of input items")
	}

	var items []responsesInputItem
	if err := json.Unmarshal(trimmed, &items); err != nil {
		return nil, models.ErrBadRequest("invalid_input", "invalid input array: "+models.DescribeJSONError(err))
	}

	var msgs []models.Message
	// openCalls has the IDs of the calls that still wait for their output. An
	// output names its call by ID alone, so no two calls may wait under one ID.
	// Some servers use an ID again in a later turn: an answered call frees its ID.
	openCalls := make(map[string]bool)
	var pendingReasoning strings.Builder
	flushReasoningToAssistant := func() {
		if pendingReasoning.Len() == 0 {
			return
		}
		// Reasoning belongs only to an adjacent assistant turn. Never scan
		// backward across a user, tool, or system boundary and never synthesize
		// an orphan assistant message at the end of the request.
		if len(msgs) > 0 && msgs[len(msgs)-1].Role == "assistant" {
			if msgs[len(msgs)-1].ReasoningContent != "" {
				msgs[len(msgs)-1].ReasoningContent += "\n"
			}
			msgs[len(msgs)-1].ReasoningContent += pendingReasoning.String()
		}
		pendingReasoning.Reset()
	}
	for i, item := range items {
		itemType := item.Type
		if itemType == "" && item.Role != "" {
			itemType = "message"
		}
		switch itemType {
		case "message":
			role := item.Role
			if role == "developer" {
				role = "system"
			}
			if role == "" {
				return nil, models.ErrBadRequest("invalid_input", fmt.Sprintf("input[%d]: message role is required", i))
			}
			content, err := translateMessageContent(role, item.Content)
			if err != nil {
				return nil, err
			}
			if role != "assistant" {
				// A new non-assistant turn ends any pending reasoning from the
				// preceding turn; discard it instead of leaking it forward.
				pendingReasoning.Reset()
			}
			msg := models.Message{Role: role, Content: content}
			if role == "assistant" && pendingReasoning.Len() > 0 {
				msg.ReasoningContent = pendingReasoning.String()
				pendingReasoning.Reset()
			}
			msgs = append(msgs, msg)

		case "function_call":
			callID := strings.TrimSpace(item.CallID)
			if callID == "" {
				callID = strings.TrimSpace(item.ID)
			}
			if callID == "" {
				callID = models.NewToolCallID()
			}
			if openCalls[callID] {
				return nil, models.ErrBadRequest("invalid_input", fmt.Sprintf("input[%d]: function_call repeats the call_id of an earlier function_call that has no function_call_output yet", i))
			}
			openCalls[callID] = true
			args := item.Arguments
			if strings.TrimSpace(args) == "" {
				args = "{}"
			}
			tc := models.ToolCall{
				ID:   callID,
				Type: "function",
				Function: models.FunctionCall{
					Name:      item.Name,
					Arguments: args,
				},
			}
			// Coalesce consecutive function_call items (and attach to an
			// immediately preceding assistant message) so parallel calls
			// preserve strict role alternation on Gemini/Anthropic upstreams.
			if len(msgs) > 0 && msgs[len(msgs)-1].Role == "assistant" {
				if pendingReasoning.Len() > 0 {
					if msgs[len(msgs)-1].ReasoningContent != "" {
						msgs[len(msgs)-1].ReasoningContent += "\n"
					}
					msgs[len(msgs)-1].ReasoningContent += pendingReasoning.String()
					pendingReasoning.Reset()
				}
				msgs[len(msgs)-1].ToolCalls = append(msgs[len(msgs)-1].ToolCalls, tc)
			} else {
				msg := models.Message{Role: "assistant", ToolCalls: []models.ToolCall{tc}}
				if pendingReasoning.Len() > 0 {
					msg.ReasoningContent = pendingReasoning.String()
					pendingReasoning.Reset()
				}
				msgs = append(msgs, msg)
			}

		case "function_call_output":
			// Tool output starts a new non-assistant boundary.
			pendingReasoning.Reset()
			callID := strings.TrimSpace(item.CallID)
			if callID == "" {
				return nil, models.ErrBadRequest("invalid_input", fmt.Sprintf("input[%d]: function_call_output requires call_id", i))
			}
			if !openCalls[callID] {
				return nil, models.ErrBadRequest("invalid_input", fmt.Sprintf("input[%d]: function_call_output must have the call_id of an earlier function_call that has no output yet", i))
			}
			delete(openCalls, callID)
			outStr, err := extractFunctionCallOutput(item.Output)
			if err != nil {
				return nil, err
			}
			content, _ := json.Marshal(outStr)
			msgs = append(msgs, models.Message{
				Role:       "tool",
				ToolCallID: callID,
				Content:    content,
			})

		case "reasoning":
			// Responses clients echo reasoning summaries in the next request.
			// Preserve that context for non-native providers instead of silently
			// dropping it. Attach it to the following assistant item when one is
			// present; otherwise flush it as a standalone assistant message.
			for _, part := range item.Summary {
				if strings.TrimSpace(part.Text) == "" {
					continue
				}
				if pendingReasoning.Len() > 0 {
					pendingReasoning.WriteString("\n")
				}
				pendingReasoning.WriteString(part.Text)
			}
			continue

		case "item_reference":
			return nil, models.ErrBadRequest(
				"unsupported_responses_feature",
				"item_reference input items are not supported when translating /v1/responses to a non-native provider",
			)

		default:
			return nil, models.ErrBadRequest(
				"unsupported_responses_feature",
				fmt.Sprintf("input item type %q is not supported when translating /v1/responses to a non-native provider", itemType),
			)
		}
	}
	flushReasoningToAssistant()

	return msgs, nil
}

func translateMessageContent(role string, raw json.RawMessage) (json.RawMessage, error) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return json.RawMessage(`""`), nil
	}
	if trimmed[0] == '"' {
		return append(json.RawMessage(nil), trimmed...), nil
	}
	if trimmed[0] != '[' {
		return nil, models.ErrBadRequest("invalid_input", "message content must be a string or an array of content parts")
	}

	var parts []responsesContentPart
	if err := json.Unmarshal(trimmed, &parts); err != nil {
		return nil, models.ErrBadRequest("invalid_input", "invalid message content parts: "+models.DescribeJSONError(err))
	}
	if len(parts) == 0 {
		return json.RawMessage(`""`), nil
	}

	var canonicalParts []map[string]any
	allPlainText := true
	var singleText string

	for _, p := range parts {
		switch p.Type {
		case "input_text", "output_text", "text":
			canonicalParts = append(canonicalParts, map[string]any{
				"type": "text",
				"text": p.Text,
			})
			singleText = p.Text

		case "refusal":
			canonicalParts = append(canonicalParts, map[string]any{
				"type": "text",
				"text": p.Refusal,
			})
			singleText = p.Refusal

		case "input_image":
			allPlainText = false
			if strings.TrimSpace(p.ImageURL) == "" {
				if strings.TrimSpace(p.FileID) != "" {
					return nil, models.ErrBadRequest(
						"unsupported_responses_feature",
						"input_image with file_id is not supported when translating /v1/responses to a non-native provider; provide image_url",
					)
				}
				return nil, models.ErrBadRequest("invalid_input", "input_image requires image_url")
			}
			img := map[string]any{"url": p.ImageURL}
			if p.Detail != "" {
				img["detail"] = p.Detail
			}
			canonicalParts = append(canonicalParts, map[string]any{
				"type":      "image_url",
				"image_url": img,
			})

		case "input_file":
			allPlainText = false
			if strings.TrimSpace(p.FileData) == "" && strings.TrimSpace(p.FileURL) == "" {
				if strings.TrimSpace(p.FileID) != "" {
					return nil, models.ErrBadRequest(
						"unsupported_responses_feature",
						"input_file with file_id is not supported when translating /v1/responses to a non-native provider; provide file_data or file_url",
					)
				}
				return nil, models.ErrBadRequest("invalid_input", "input_file requires file_data or file_url")
			}
			fileURL := models.FileLink(p.FileURL)
			if fileURL == "" && strings.TrimSpace(p.FileURL) != "" {
				return nil, models.ErrBadRequest("invalid_input", "input_file file_url must be an http:// or https:// URL")
			}
			if fileURL != "" && role != "user" {
				// Anthropic and Gemini take instructions as text only, and no
				// provider takes a file in an earlier answer. File data in the
				// same part does not change this: the link would be lost.
				return nil, models.ErrBadRequest(
					"unsupported_responses_feature",
					"input_file with file_url is only supported in user messages when translating /v1/responses to a non-native provider",
				)
			}
			fileObj := map[string]any{}
			if p.FileData != "" {
				fileObj["file_data"] = p.FileData
			}
			if fileURL != "" {
				fileObj["file_url"] = fileURL
			}
			if p.Filename != "" {
				fileObj["filename"] = p.Filename
			}
			canonicalParts = append(canonicalParts, map[string]any{
				"type": "file",
				"file": fileObj,
			})

		case "input_audio":
			allPlainText = false
			canonicalParts = append(canonicalParts, map[string]any{
				"type":        "input_audio",
				"input_audio": p.InputAudio,
			})

		default:
			return nil, models.ErrBadRequest(
				"unsupported_responses_feature",
				fmt.Sprintf("content part type %q is not supported when translating /v1/responses to a non-native provider", p.Type),
			)
		}
	}

	if allPlainText && len(canonicalParts) == 1 {
		b, _ := json.Marshal(singleText)
		return b, nil
	}
	b, err := json.Marshal(canonicalParts)
	if err != nil {
		return nil, models.ErrBadRequest("invalid_input", "failed to encode message content: "+err.Error())
	}
	return b, nil
}

func extractFunctionCallOutput(raw json.RawMessage) (string, error) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return "", nil
	}
	if trimmed[0] == '"' {
		var s string
		if err := json.Unmarshal(trimmed, &s); err != nil {
			return "", models.ErrBadRequest("invalid_input", "invalid function_call_output string: "+err.Error())
		}
		return s, nil
	}
	// Array/object tool outputs (e.g. OpenAI Agents SDK structured outputs or
	// text part arrays): if it's an array of plain text parts, join them;
	// otherwise serialize cleanly as compact JSON.
	if trimmed[0] == '[' {
		var parts []responsesContentPart
		if json.Unmarshal(trimmed, &parts) == nil && len(parts) > 0 {
			allText := true
			var sb strings.Builder
			for _, p := range parts {
				switch p.Type {
				case "input_text", "output_text", "text":
					sb.WriteString(p.Text)
				default:
					allText = false
				}
			}
			if allText {
				return sb.String(), nil
			}
		}
	}
	var compact bytes.Buffer
	if json.Compact(&compact, trimmed) == nil {
		return compact.String(), nil
	}
	return string(trimmed), nil
}

func translateTools(rawTools []json.RawMessage) ([]models.Tool, error) {
	if len(rawTools) == 0 {
		return nil, nil
	}
	out := make([]models.Tool, 0, len(rawTools))
	for i, raw := range rawTools {
		var td responsesToolDef
		if err := json.Unmarshal(raw, &td); err != nil {
			return nil, models.ErrBadRequest("invalid_tools", fmt.Sprintf("tools[%d]: %s", i, models.DescribeJSONError(err)))
		}
		if td.Type != "function" {
			return nil, models.ErrBadRequest(
				"unsupported_tool",
				fmt.Sprintf("tool type %q is not supported when translating /v1/responses to a non-native provider", td.Type),
			)
		}
		// Preserve explicit strict: true/false; leave omitted strict nil so
		// non-native providers (e.g. Gemini) do not reject unconstrained
		// schemas that omit strict.
		fn := models.ToolFunction{
			Name:        td.Name,
			Description: td.Description,
			Parameters:  td.Parameters,
			Strict:      td.Strict,
		}
		// Defensive support if a caller sent nested function fields.
		if fn.Name == "" && td.Function != nil {
			fn.Name = td.Function.Name
			if fn.Description == "" {
				fn.Description = td.Function.Description
			}
			if len(fn.Parameters) == 0 {
				fn.Parameters = td.Function.Parameters
			}
			if fn.Strict == nil {
				fn.Strict = td.Function.Strict
			}
		}
		if fn.Name == "" {
			return nil, models.ErrBadRequest("invalid_tools", fmt.Sprintf("tools[%d]: function tool requires name", i))
		}
		out = append(out, models.Tool{
			Type:     "function",
			Function: fn,
		})
	}
	return out, nil
}

func translateToolChoice(raw json.RawMessage) (json.RawMessage, error) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return nil, nil
	}
	if trimmed[0] == '"' {
		var s string
		if err := json.Unmarshal(trimmed, &s); err != nil {
			return nil, models.ErrBadRequest("invalid_tool_choice", "invalid tool_choice string")
		}
		switch s {
		case "auto", "none", "required":
			return append(json.RawMessage(nil), trimmed...), nil
		default:
			return nil, models.ErrBadRequest("invalid_tool_choice", fmt.Sprintf("unsupported tool_choice %q", s))
		}
	}
	if trimmed[0] != '{' {
		return nil, models.ErrBadRequest("invalid_tool_choice", "tool_choice must be a string or an object")
	}

	var obj struct {
		Type     string `json:"type"`
		Name     string `json:"name"`
		Function *struct {
			Name string `json:"name"`
		} `json:"function"`
		Mode  string `json:"mode"`
		Tools []struct {
			Type     string `json:"type"`
			Name     string `json:"name"`
			Function *struct {
				Name string `json:"name"`
			} `json:"function"`
		} `json:"tools"`
		AllowedTools *struct {
			Mode  string `json:"mode"`
			Tools []struct {
				Type     string `json:"type"`
				Name     string `json:"name"`
				Function *struct {
					Name string `json:"name"`
				} `json:"function"`
			} `json:"tools"`
		} `json:"allowed_tools"`
	}
	if err := json.Unmarshal(trimmed, &obj); err != nil {
		return nil, models.ErrBadRequest("invalid_tool_choice", "invalid tool_choice object: "+models.DescribeJSONError(err))
	}

	switch obj.Type {
	case "auto", "none", "required":
		b, _ := json.Marshal(obj.Type)
		return b, nil

	case "function":
		name := obj.Name
		if name == "" && obj.Function != nil {
			name = obj.Function.Name
		}
		if name == "" {
			return nil, models.ErrBadRequest("invalid_tool_choice", "function tool_choice requires name")
		}
		b, _ := json.Marshal(map[string]any{
			"type":     "function",
			"function": map[string]string{"name": name},
		})
		return b, nil

	case "allowed_tools":
		mode := obj.Mode
		srcTools := obj.Tools
		if obj.AllowedTools != nil {
			if mode == "" {
				mode = obj.AllowedTools.Mode
			}
			if len(srcTools) == 0 {
				srcTools = obj.AllowedTools.Tools
			}
		}
		if mode != "auto" && mode != "required" {
			return nil, models.ErrBadRequest("invalid_tool_choice", "allowed_tools.mode must be auto or required")
		}
		if len(srcTools) == 0 {
			return nil, models.ErrBadRequest("invalid_tool_choice", "allowed_tools.tools must not be empty")
		}
		canonTools := make([]map[string]any, 0, len(srcTools))
		for _, st := range srcTools {
			if st.Type != "function" {
				return nil, models.ErrBadRequest("unsupported_tool", fmt.Sprintf("allowed_tools entry type %q is not supported", st.Type))
			}
			name := st.Name
			if name == "" && st.Function != nil {
				name = st.Function.Name
			}
			if name == "" {
				return nil, models.ErrBadRequest("invalid_tool_choice", "allowed_tools function entry requires name")
			}
			canonTools = append(canonTools, map[string]any{
				"type":     "function",
				"function": map[string]string{"name": name},
			})
		}
		b, _ := json.Marshal(map[string]any{
			"type": "allowed_tools",
			"allowed_tools": map[string]any{
				"mode":  mode,
				"tools": canonTools,
			},
		})
		return b, nil

	default:
		return nil, models.ErrBadRequest("unsupported_tool", fmt.Sprintf("tool_choice type %q is not supported when translating /v1/responses to a non-native provider", obj.Type))
	}
}

func translateTextFormat(text *responsesTextConfig) (*models.ResponseFormat, error) {
	if text == nil || !hasNonNullValue(text.Format) {
		return nil, nil
	}
	var tf struct {
		Type        string          `json:"type"`
		Name        string          `json:"name,omitempty"`
		Description string          `json:"description,omitempty"`
		Schema      json.RawMessage `json:"schema,omitempty"`
		Strict      *bool           `json:"strict,omitempty"`
	}
	if err := json.Unmarshal(text.Format, &tf); err != nil {
		return nil, models.ErrBadRequest("invalid_request", "invalid text.format: "+models.DescribeJSONError(err))
	}
	switch tf.Type {
	case "", "text":
		return nil, nil
	case "json_object":
		return &models.ResponseFormat{Type: "json_object"}, nil
	case "json_schema":
		name := tf.Name
		if name == "" {
			name = "response"
		}
		payload := struct {
			Name        string          `json:"name"`
			Description string          `json:"description,omitempty"`
			Schema      json.RawMessage `json:"schema,omitempty"`
			Strict      *bool           `json:"strict,omitempty"`
		}{
			Name:        name,
			Description: tf.Description,
			Schema:      tf.Schema,
			Strict:      tf.Strict,
		}
		jsRaw, err := json.Marshal(payload)
		if err != nil {
			return nil, models.ErrBadRequest("invalid_request", "failed to encode text.format json_schema: "+err.Error())
		}
		return &models.ResponseFormat{
			Type:       "json_schema",
			JSONSchema: jsRaw,
		}, nil
	default:
		return nil, models.ErrBadRequest("invalid_request", fmt.Sprintf("unsupported text.format type %q", tf.Type))
	}
}
