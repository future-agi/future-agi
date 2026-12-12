package server

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func errInputRedactionFailed() *models.APIError {
	return models.ErrGuardrailBlocked(
		"input_redaction_failed",
		"Request could not be safely redacted before forwarding",
	)
}

// snapshotGuardrailMessages deep-copies the initial guardrail projection
// messages before pre-stage guardrails run so native wire-body commits can
// detect exact changes without re-reading mutated slices.
func snapshotGuardrailMessages(req *models.ChatCompletionRequest) []models.Message {
	if req == nil || len(req.Messages) == 0 {
		return nil
	}
	raw, err := json.Marshal(req.Messages)
	if err != nil {
		return nil
	}
	var out []models.Message
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil
	}
	return out
}

func guardrailInputChanged(rc *models.RequestContext, before []models.Message) bool {
	if rc == nil {
		return false
	}
	for _, r := range rc.GuardrailResults {
		if r.WorkingInputRewritten {
			return true
		}
	}
	if len(rc.GuardrailRedactedValues) > 0 {
		return true
	}
	var after []models.Message
	if rc.GuardrailRequest != nil {
		after = rc.GuardrailRequest.Messages
	}
	if len(before) != len(after) {
		return true
	}
	for i := range before {
		if before[i].Role != after[i].Role || !bytes.Equal(before[i].Content, after[i].Content) {
			return true
		}
	}
	return false
}

// findKeyFold returns the single key in obj matching target under Unicode
// simple case-folding (matching encoding/json). If more than one key matches,
// it reports an error as defense-in-depth behind CheckUniqueKeys.
func findKeyFold(obj map[string]json.RawMessage, target string) (string, bool, error) {
	found := ""
	for k := range obj {
		if strings.EqualFold(k, target) {
			if found != "" {
				return "", false, fmt.Errorf("ambiguous JSON key for %q", target)
			}
			found = k
		}
	}
	return found, found != "", nil
}

func replaceKeyFold(obj map[string]json.RawMessage, oldKey, canonicalKey string, val json.RawMessage) {
	if oldKey != "" && oldKey != canonicalKey {
		delete(obj, oldKey)
	}
	obj[canonicalKey] = val
}

func mustMarshalJSONString(s string) json.RawMessage {
	b, _ := json.Marshal(s)
	return b
}

// scanWireBodyForRedactedValues reports whether any redacted value still
// appears in the serialized JSON wire bytes, checking both raw bytes and
// decoded JSON string tokens (catching \uXXXX escapes).
func scanWireBodyForRedactedValues(body []byte, values []string) bool {
	if len(values) == 0 {
		return false
	}
	nonEmpty := make([]string, 0, len(values))
	for _, v := range values {
		if v == "" {
			continue
		}
		if bytes.Contains(body, []byte(v)) {
			return true
		}
		nonEmpty = append(nonEmpty, v)
	}
	if len(nonEmpty) == 0 {
		return false
	}
	dec := json.NewDecoder(bytes.NewReader(body))
	dec.UseNumber()
	for {
		tok, err := dec.Token()
		if errors.Is(err, io.EOF) {
			return false
		}
		if err != nil {
			// Unparseable serialized body cannot be certified clean.
			return true
		}
		if s, ok := tok.(string); ok {
			for _, v := range nonEmpty {
				if strings.Contains(s, v) {
					return true
				}
			}
		}
	}
}

// Redaction needs every message's text. A selected blocking policy can also
// require the entire provider envelope, including options such as reasoning
// settings. Those options alone do not make a text rewrite incomplete.
func completeRedactionInput(dialect string, body []byte, rc *models.RequestContext, before []models.Message) bool {
	if rc.GuardrailRequest == nil || len(before) == 0 || len(before) != len(rc.GuardrailRequest.Messages) {
		return false
	}
	if rc.GuardrailInputUnsupported == "" {
		return true
	}
	switch dialect {
	case "responses":
		var req models.ResponsesRequest
		if json.Unmarshal(body, &req) != nil {
			return false
		}
		req.Extra = nil
		return completeResponsesInput(&req)
	case "anthropic":
		var req struct {
			System   json.RawMessage `json:"system"`
			Messages []struct {
				Content json.RawMessage `json:"content"`
			} `json:"messages"`
		}
		if json.Unmarshal(body, &req) != nil || len(req.Messages) == 0 {
			return false
		}
		if presentJSON(req.System) {
			if _, ok := strictTextContent(req.System, "anthropic", true); !ok {
				return false
			}
		}
		for _, msg := range req.Messages {
			if _, ok := strictTextContent(msg.Content, "anthropic", true); !ok {
				return false
			}
		}
		return true
	case "google":
		// NativeInspectionRequest has already decoded each turn. A file
		// omitted from the text view need not prevent a later text edit.
		for _, msg := range before {
			if _, ok := jsonString(msg.Content); !ok {
				return false
			}
		}
		return true
	}
	return false
}

func commitNativeGuardrailInput(
	dialect string, body []byte, rc *models.RequestContext, before []models.Message,
	rewrite func([]byte, []models.Message, []models.Message) ([]byte, error),
) ([]byte, *models.APIError) {
	// An unavailable view cannot produce a diff. Check it before treating
	// unchanged content as ready for dispatch.
	if rc == nil || rc.Flags.InputRemediationUnavailable ||
		(rc.Flags.InputRemediationRequired && !completeRedactionInput(dialect, body, rc, before)) {
		guardrails.SettleNativeInputRewrite(rc, false)
		return nil, errInputRedactionFailed()
	}
	if !guardrailInputChanged(rc, before) {
		return body, nil
	}
	if rc.GuardrailRequest == nil {
		guardrails.SettleNativeInputRewrite(rc, false)
		return nil, errInputRedactionFailed()
	}
	rewritten, err := rewrite(body, before, rc.GuardrailRequest.Messages)
	if err != nil || scanWireBodyForRedactedValues(rewritten, rc.GuardrailRedactedValues) {
		guardrails.SettleNativeInputRewrite(rc, false)
		return nil, errInputRedactionFailed()
	}
	guardrails.SettleNativeInputRewrite(rc, true)
	return rewritten, nil
}

func commitResponsesGuardrailInput(body []byte, rc *models.RequestContext, before []models.Message) ([]byte, *models.APIError) {
	return commitNativeGuardrailInput("responses", body, rc, before, rewriteResponsesRawBody)
}

func rewriteResponsesRawBody(body []byte, before, after []models.Message) ([]byte, error) {
	if len(before) != len(after) {
		return nil, errors.New("responses message count changed")
	}
	var rawObj map[string]json.RawMessage
	if err := json.Unmarshal(body, &rawObj); err != nil || rawObj == nil {
		return nil, errors.New("responses body is not a JSON object")
	}

	idx := 0
	instrKey, hasInstr, err := findKeyFold(rawObj, "instructions")
	if err != nil {
		return nil, err
	}
	if hasInstr && presentJSON(rawObj[instrKey]) {
		instr, ok := jsonString(rawObj[instrKey])
		if !ok {
			return nil, errors.New("responses instructions is not a string")
		}
		if instr != "" {
			if idx >= len(after) {
				return nil, errors.New("responses instructions message missing")
			}
			newInstr, ok := jsonString(after[idx].Content)
			if !ok {
				return nil, errors.New("responses redacted instructions is not a string")
			}
			if !bytes.Equal(before[idx].Content, after[idx].Content) || instrKey != "instructions" {
				replaceKeyFold(rawObj, instrKey, "instructions", mustMarshalJSONString(newInstr))
			}
			idx++
		}
	}

	inputKey, hasInput, err := findKeyFold(rawObj, "input")
	if err != nil {
		return nil, err
	}
	if hasInput {
		rawInput := rawObj[inputKey]
		if inputStr, ok := jsonString(rawInput); ok {
			if inputStr != "" {
				if idx >= len(after) {
					return nil, errors.New("responses input message missing")
				}
				newInput, ok := jsonString(after[idx].Content)
				if !ok {
					return nil, errors.New("responses redacted input is not a string")
				}
				replaceKeyFold(rawObj, inputKey, "input", mustMarshalJSONString(newInput))
				idx++
			}
		} else {
			var items []json.RawMessage
			if err := json.Unmarshal(rawInput, &items); err != nil {
				return nil, errors.New("responses input has unsupported JSON shape")
			}
			for i, rawItem := range items {
				var itemObj map[string]json.RawMessage
				if err := json.Unmarshal(rawItem, &itemObj); err != nil || itemObj == nil {
					return nil, errors.New("responses input item is not an object")
				}
				typeKey, hasType, err := findKeyFold(itemObj, "type")
				if err != nil {
					return nil, err
				}
				var itemType string
				if hasType {
					itemType, _ = jsonString(itemObj[typeKey])
				}

				targetCanon := "content"
				switch itemType {
				case "function_call_output":
					targetCanon = "output"
				case "function_call":
					targetCanon = "arguments"
				}
				fieldKey, hasField, err := findKeyFold(itemObj, targetCanon)
				if err != nil {
					return nil, err
				}
				if !hasField {
					continue
				}
				var origText string
				if targetCanon == "arguments" {
					origText, _ = jsonString(itemObj[fieldKey])
				} else {
					origText = contentText(itemObj[fieldKey])
				}
				if origText == "" {
					continue
				}
				if idx >= len(after) {
					return nil, errors.New("responses item message missing")
				}
				if !bytes.Equal(before[idx].Content, after[idx].Content) {
					newText, ok := jsonString(after[idx].Content)
					if !ok {
						return nil, errors.New("responses redacted item content is not a string")
					}
					if targetCanon == "arguments" {
						replaceKeyFold(itemObj, fieldKey, "arguments", mustMarshalJSONString(newText))
					} else {
						updated, err := rewriteTextOrPartsField(itemObj[fieldKey], newText, "input_text")
						if err != nil {
							return nil, err
						}
						replaceKeyFold(itemObj, fieldKey, targetCanon, updated)
					}
					encodedItem, err := json.Marshal(itemObj)
					if err != nil {
						return nil, err
					}
					items[i] = encodedItem
				}
				idx++
			}
			encodedItems, err := json.Marshal(items)
			if err != nil {
				return nil, err
			}
			replaceKeyFold(rawObj, inputKey, "input", encodedItems)
		}
	}

	if idx != len(after) {
		return nil, errors.New("responses projection mismatch")
	}
	return json.Marshal(rawObj)
}

func commitAnthropicGuardrailInput(body []byte, rc *models.RequestContext, before []models.Message) ([]byte, *models.APIError) {
	return commitNativeGuardrailInput("anthropic", body, rc, before, rewriteAnthropicRawBody)
}

func rewriteAnthropicRawBody(body []byte, before, after []models.Message) ([]byte, error) {
	if len(before) != len(after) {
		return nil, errors.New("anthropic message count changed")
	}
	var rawObj map[string]json.RawMessage
	if err := json.Unmarshal(body, &rawObj); err != nil || rawObj == nil {
		return nil, errors.New("anthropic body is not a JSON object")
	}

	idx := 0
	sysKey, hasSys, err := findKeyFold(rawObj, "system")
	if err != nil {
		return nil, err
	}
	if hasSys && strings.TrimSpace(string(rawObj[sysKey])) != "null" {
		if idx >= len(after) {
			return nil, errors.New("anthropic system message missing")
		}
		if !bytes.Equal(before[idx].Content, after[idx].Content) {
			newText, ok := jsonString(after[idx].Content)
			if !ok {
				return nil, errors.New("anthropic redacted system content is not a string")
			}
			updated, err := rewriteTextOrPartsField(rawObj[sysKey], newText, "text")
			if err != nil {
				return nil, err
			}
			replaceKeyFold(rawObj, sysKey, "system", updated)
		}
		idx++
	}

	msgsKey, hasMsgs, err := findKeyFold(rawObj, "messages")
	if err != nil {
		return nil, err
	}
	if !hasMsgs {
		return nil, errors.New("anthropic messages missing")
	}
	var rawMsgs []json.RawMessage
	if err := json.Unmarshal(rawObj[msgsKey], &rawMsgs); err != nil {
		return nil, errors.New("anthropic messages is not an array")
	}

	for i, rawMsg := range rawMsgs {
		var msgObj map[string]json.RawMessage
		if err := json.Unmarshal(rawMsg, &msgObj); err != nil || msgObj == nil {
			return nil, errors.New("anthropic message is not an object")
		}
		roleKey, _, err := findKeyFold(msgObj, "role")
		if err != nil {
			return nil, err
		}
		role, _ := jsonString(msgObj[roleKey])
		contentKey, hasContent, err := findKeyFold(msgObj, "content")
		if err != nil {
			return nil, err
		}
		if !hasContent {
			return nil, errors.New("anthropic message content missing")
		}
		rawContent := msgObj[contentKey]
		if _, ok := jsonString(rawContent); ok {
			if idx >= len(after) {
				return nil, errors.New("anthropic string message missing")
			}
			if !bytes.Equal(before[idx].Content, after[idx].Content) {
				newText, ok := jsonString(after[idx].Content)
				if !ok {
					return nil, errors.New("anthropic redacted message content is not a string")
				}
				replaceKeyFold(msgObj, contentKey, "content", mustMarshalJSONString(newText))
				encodedMsg, err := json.Marshal(msgObj)
				if err != nil {
					return nil, err
				}
				rawMsgs[i] = encodedMsg
			}
			idx++
			continue
		}

		var blocks []json.RawMessage
		if err := json.Unmarshal(rawContent, &blocks); err != nil {
			return nil, errors.New("anthropic message content has unsupported shape")
		}
		hasToolResult := false
		if role == "user" {
			for _, b := range blocks {
				var blk map[string]json.RawMessage
				if json.Unmarshal(b, &blk) == nil {
					if tk, ok, _ := findKeyFold(blk, "type"); ok {
						if t, _ := jsonString(blk[tk]); t == "tool_result" {
							hasToolResult = true
							break
						}
					}
				}
			}
		}
		if hasToolResult {
			// Count tool_result messages + optional regular user message.
			seenIDs := make(map[string]int)
			regularCount := 0
			for _, b := range blocks {
				var blk map[string]json.RawMessage
				if err := json.Unmarshal(b, &blk); err != nil {
					return nil, err
				}
				tk, _, err := findKeyFold(blk, "type")
				if err != nil {
					return nil, err
				}
				t, _ := jsonString(blk[tk])
				if t == "tool_result" {
					ik, _, err := findKeyFold(blk, "tool_use_id")
					if err != nil {
						return nil, err
					}
					id, _ := jsonString(blk[ik])
					seenIDs[id]++
				} else {
					regularCount++
				}
			}
			totalMsgs := len(seenIDs)
			if regularCount > 0 {
				totalMsgs++
			}
			if idx+totalMsgs > len(after) {
				return nil, errors.New("anthropic tool_result message count mismatch")
			}
			for j := 0; j < totalMsgs; j++ {
				if !bytes.Equal(before[idx+j].Content, after[idx+j].Content) {
					return nil, errors.New("anthropic tool_result block rewrite is not representable")
				}
			}
			idx += totalMsgs
			continue
		}

		if idx >= len(after) {
			return nil, errors.New("anthropic block message missing")
		}
		if !bytes.Equal(before[idx].Content, after[idx].Content) {
			newText, ok := jsonString(after[idx].Content)
			if !ok {
				return nil, errors.New("anthropic redacted block content is not a string")
			}
			updated, err := rewriteTextOrPartsField(rawContent, newText, "text")
			if err != nil {
				return nil, err
			}
			replaceKeyFold(msgObj, contentKey, "content", updated)
			encodedMsg, err := json.Marshal(msgObj)
			if err != nil {
				return nil, err
			}
			rawMsgs[i] = encodedMsg
		}
		idx++
	}

	if idx != len(after) {
		return nil, errors.New("anthropic projection mismatch")
	}
	encodedMsgs, err := json.Marshal(rawMsgs)
	if err != nil {
		return nil, err
	}
	replaceKeyFold(rawObj, msgsKey, "messages", encodedMsgs)
	return json.Marshal(rawObj)
}

func commitGenAIGuardrailInput(body []byte, rc *models.RequestContext, before []models.Message) ([]byte, *models.APIError) {
	return commitNativeGuardrailInput("google", body, rc, before, rewriteGenAIRawBody)
}

func rewriteGenAIRawBody(body []byte, before, after []models.Message) ([]byte, error) {
	if len(before) != len(after) {
		return nil, errors.New("genai message count changed")
	}
	var rawObj map[string]json.RawMessage
	if err := json.Unmarshal(body, &rawObj); err != nil || rawObj == nil {
		return nil, errors.New("genai body is not a JSON object")
	}

	idx := 0
	for _, sysTarget := range []string{"systemInstruction", "system_instruction"} {
		sysKey, hasSys, err := findKeyFold(rawObj, sysTarget)
		if err != nil {
			return nil, err
		}
		if !hasSys || strings.TrimSpace(string(rawObj[sysKey])) == "null" {
			continue
		}
		var sysObj map[string]json.RawMessage
		if err := json.Unmarshal(rawObj[sysKey], &sysObj); err != nil || sysObj == nil {
			return nil, errors.New("genai systemInstruction is not an object")
		}
		partsKey, hasParts, err := findKeyFold(sysObj, "parts")
		if err != nil {
			return nil, err
		}
		if hasParts && contentText(sysObj[partsKey]) != "" {
			if idx >= len(after) {
				return nil, errors.New("genai system message missing")
			}
			if !bytes.Equal(before[idx].Content, after[idx].Content) {
				newText, ok := jsonString(after[idx].Content)
				if !ok {
					return nil, errors.New("genai redacted system text is not a string")
				}
				updatedParts, err := rewriteGenAIParts(sysObj[partsKey], newText)
				if err != nil {
					return nil, err
				}
				replaceKeyFold(sysObj, partsKey, "parts", updatedParts)
				encodedSys, err := json.Marshal(sysObj)
				if err != nil {
					return nil, err
				}
				rawObj[sysKey] = encodedSys
			}
			idx++
		}
		break
	}

	contentsKey, hasContents, err := findKeyFold(rawObj, "contents")
	if err != nil {
		return nil, err
	}
	if !hasContents {
		return nil, errors.New("genai contents missing")
	}
	var rawContents []json.RawMessage
	if err := json.Unmarshal(rawObj[contentsKey], &rawContents); err != nil {
		return nil, errors.New("genai contents is not an array")
	}

	for i, rawContent := range rawContents {
		var contentObj map[string]json.RawMessage
		if err := json.Unmarshal(rawContent, &contentObj); err != nil || contentObj == nil {
			return nil, errors.New("genai content item is not an object")
		}
		partsKey, hasParts, err := findKeyFold(contentObj, "parts")
		if err != nil {
			return nil, err
		}
		if !hasParts {
			continue
		}
		var parts []json.RawMessage
		if err := json.Unmarshal(contentObj[partsKey], &parts); err != nil {
			return nil, errors.New("genai parts is not an array")
		}
		roleKey, _, err := findKeyFold(contentObj, "role")
		if err != nil {
			return nil, err
		}
		role, _ := jsonString(contentObj[roleKey])
		hasPrimary := false
		toolRespCount := 0
		for _, p := range parts {
			var pObj map[string]json.RawMessage
			if err := json.Unmarshal(p, &pObj); err != nil || pObj == nil {
				return nil, errors.New("genai part is not an object")
			}
			if tk, ok, _ := findKeyFold(pObj, "text"); ok {
				if s, ok := jsonString(pObj[tk]); ok && s != "" {
					hasPrimary = true
				}
			}
			// Match translateContent: model turns drop media, and only
			// user image files contribute a canonical message.
			if role != "model" {
				if key, ok, _ := findKeyFold(pObj, "inlineData"); ok && presentJSON(pObj[key]) {
					hasPrimary = true
				}
				if key, ok, _ := findKeyFold(pObj, "fileData"); ok {
					var file struct {
						MimeType string `json:"mimeType"`
					}
					if err := json.Unmarshal(pObj[key], &file); err != nil {
						return nil, err
					}
					if strings.HasPrefix(strings.ToLower(file.MimeType), "image/") {
						hasPrimary = true
					}
				}
			}
			if _, ok, _ := findKeyFold(pObj, "functionCall"); ok {
				hasPrimary = true
			}
			if _, ok, _ := findKeyFold(pObj, "function_call"); ok {
				hasPrimary = true
			}
			if _, ok, _ := findKeyFold(pObj, "functionResponse"); ok {
				toolRespCount++
			}
			if _, ok, _ := findKeyFold(pObj, "function_response"); ok {
				toolRespCount++
			}
		}

		if toolRespCount > 0 {
			if idx+toolRespCount > len(after) {
				return nil, errors.New("genai functionResponse message count mismatch")
			}
			for j := 0; j < toolRespCount; j++ {
				if !bytes.Equal(before[idx+j].Content, after[idx+j].Content) {
					return nil, errors.New("genai functionResponse rewrite is not representable")
				}
			}
			idx += toolRespCount
		}
		if hasPrimary {
			if idx >= len(after) {
				return nil, errors.New("genai primary message missing")
			}
			if !bytes.Equal(before[idx].Content, after[idx].Content) {
				newText, ok := jsonString(after[idx].Content)
				if !ok {
					return nil, errors.New("genai redacted content is not a string")
				}
				updatedParts, err := rewriteGenAIParts(contentObj[partsKey], newText)
				if err != nil {
					return nil, err
				}
				replaceKeyFold(contentObj, partsKey, "parts", updatedParts)
				encodedContent, err := json.Marshal(contentObj)
				if err != nil {
					return nil, err
				}
				rawContents[i] = encodedContent
			}
			idx++
		}
	}

	if idx != len(after) {
		return nil, errors.New("genai projection mismatch")
	}
	encodedContents, err := json.Marshal(rawContents)
	if err != nil {
		return nil, err
	}
	replaceKeyFold(rawObj, contentsKey, "contents", encodedContents)
	return json.Marshal(rawObj)
}

// rewriteTextOrPartsField rewrites either a plain JSON string or an array of
// typed content blocks (e.g. OpenAI Responses / Anthropic text blocks) with
// newText while preserving non-text fields and other blocks when representable.
func rewriteTextOrPartsField(raw json.RawMessage, newText, defaultType string) (json.RawMessage, error) {
	if _, ok := jsonString(raw); ok {
		return mustMarshalJSONString(newText), nil
	}
	var parts []json.RawMessage
	if err := json.Unmarshal(raw, &parts); err != nil || len(parts) == 0 {
		return nil, errors.New("content is neither string nor non-empty parts array")
	}
	var textIdxs []int
	origTexts := make([]string, 0, len(parts))
	partObjs := make([]map[string]json.RawMessage, len(parts))
	for i, p := range parts {
		var obj map[string]json.RawMessage
		if err := json.Unmarshal(p, &obj); err != nil || obj == nil {
			return nil, errors.New("content part is not an object")
		}
		partObjs[i] = obj
		tk, hasText, err := findKeyFold(obj, "text")
		if err != nil {
			return nil, err
		}
		if hasText {
			if s, ok := jsonString(obj[tk]); ok {
				textIdxs = append(textIdxs, i)
				origTexts = append(origTexts, s)
			}
		}
	}
	if len(textIdxs) == 0 {
		return nil, errors.New("no text parts available to rewrite")
	}
	if len(textIdxs) == 1 {
		obj := partObjs[textIdxs[0]]
		tk, _, _ := findKeyFold(obj, "text")
		replaceKeyFold(obj, tk, "text", mustMarshalJSONString(newText))
		encoded, err := json.Marshal(obj)
		if err != nil {
			return nil, err
		}
		parts[textIdxs[0]] = encoded
		return json.Marshal(parts)
	}
	// Multiple text parts: attempt 1-to-1 split when original parts had no newlines.
	hasEmbeddedNewline := false
	for _, s := range origTexts {
		if strings.Contains(s, "\n") {
			hasEmbeddedNewline = true
			break
		}
	}
	if !hasEmbeddedNewline {
		split := strings.Split(newText, "\n")
		if len(split) == len(textIdxs) {
			for k, partIdx := range textIdxs {
				obj := partObjs[partIdx]
				tk, _, _ := findKeyFold(obj, "text")
				replaceKeyFold(obj, tk, "text", mustMarshalJSONString(split[k]))
				encoded, err := json.Marshal(obj)
				if err != nil {
					return nil, err
				}
				parts[partIdx] = encoded
			}
			return json.Marshal(parts)
		}
	}
	// If all parts are plain text parts (no extra metadata like cache_control),
	// collapse to one text part with the same type.
	if len(textIdxs) == len(parts) {
		partType := defaultType
		if typeKey, ok, _ := findKeyFold(partObjs[0], "type"); ok {
			if t, ok := jsonString(partObjs[0][typeKey]); ok && t != "" {
				partType = t
			}
		}
		for _, obj := range partObjs {
			for key := range obj {
				if !strings.EqualFold(key, "text") && !strings.EqualFold(key, "type") {
					return nil, errors.New("multi-part text metadata cannot be collapsed safely")
				}
			}
		}
		collapsed := []map[string]string{{"type": partType, "text": newText}}
		return json.Marshal(collapsed)
	}
	return nil, errors.New("multi-part content rewrite is not representable")
}

// rewriteGenAIParts rewrites text parts in a GenAI parts array while preserving
// non-text parts when representable.
func rewriteGenAIParts(raw json.RawMessage, newText string) (json.RawMessage, error) {
	var parts []json.RawMessage
	if err := json.Unmarshal(raw, &parts); err != nil || len(parts) == 0 {
		return nil, errors.New("genai parts is not a non-empty array")
	}
	var textIdxs []int
	origTexts := make([]string, 0, len(parts))
	partObjs := make([]map[string]json.RawMessage, len(parts))
	for i, p := range parts {
		var obj map[string]json.RawMessage
		if err := json.Unmarshal(p, &obj); err != nil || obj == nil {
			return nil, errors.New("genai part is not an object")
		}
		partObjs[i] = obj
		tk, hasText, err := findKeyFold(obj, "text")
		if err != nil {
			return nil, err
		}
		if hasText {
			if s, ok := jsonString(obj[tk]); ok && s != "" {
				textIdxs = append(textIdxs, i)
				origTexts = append(origTexts, s)
			}
		}
	}
	if len(textIdxs) == 0 {
		return nil, errors.New("no genai text parts available to rewrite")
	}
	if len(textIdxs) == 1 {
		obj := partObjs[textIdxs[0]]
		tk, _, _ := findKeyFold(obj, "text")
		replaceKeyFold(obj, tk, "text", mustMarshalJSONString(newText))
		encoded, err := json.Marshal(obj)
		if err != nil {
			return nil, err
		}
		parts[textIdxs[0]] = encoded
		return json.Marshal(parts)
	}
	hasEmbeddedNewline := false
	for _, s := range origTexts {
		if strings.Contains(s, "\n") {
			hasEmbeddedNewline = true
			break
		}
	}
	if !hasEmbeddedNewline {
		split := strings.Split(newText, "\n")
		if len(split) == len(textIdxs) {
			for k, partIdx := range textIdxs {
				obj := partObjs[partIdx]
				tk, _, _ := findKeyFold(obj, "text")
				replaceKeyFold(obj, tk, "text", mustMarshalJSONString(split[k]))
				encoded, err := json.Marshal(obj)
				if err != nil {
					return nil, err
				}
				parts[partIdx] = encoded
			}
			return json.Marshal(parts)
		}
	}
	if len(textIdxs) == len(parts) {
		for _, obj := range partObjs {
			if len(obj) > 1 {
				return nil, errors.New("genai multi-part metadata cannot be collapsed safely")
			}
		}
		collapsed := []map[string]string{{"text": newText}}
		return json.Marshal(collapsed)
	}
	return nil, errors.New("genai multi-part content rewrite is not representable")
}
