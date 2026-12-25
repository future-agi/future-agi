package models

import (
	"encoding/json"
	"strings"
)

// ResponsesOmittedParams names the chat parameters set on req that the
// Responses route omits: stop, seed, logprobs, top_logprobs, the penalties,
// logit_bias, n > 1, prediction, web_search_options, and Azure's data_sources and
// user_security_context. A value that changes nothing (a zero penalty, logprobs
// false, an empty stop, a logit_bias of zeros, n of 1) is not counted. It is
// the one support table for the provider's dispatch warning and for notes a
// response-cache hit reports about the request it answers.
func ResponsesOmittedParams(req *ChatCompletionRequest) []string {
	if req == nil {
		return nil
	}
	var params []string
	if responsesStopSet(req.Stop) {
		params = append(params, "stop")
	}
	if req.Seed != nil {
		params = append(params, "seed")
	}
	if req.Logprobs != nil && *req.Logprobs {
		params = append(params, "logprobs")
	}
	if req.TopLogprobs != nil && *req.TopLogprobs > 0 {
		params = append(params, "top_logprobs")
	}
	if req.FrequencyPenalty != nil && *req.FrequencyPenalty != 0 {
		params = append(params, "frequency_penalty")
	}
	if req.PresencePenalty != nil && *req.PresencePenalty != 0 {
		params = append(params, "presence_penalty")
	}
	for _, bias := range req.LogitBias {
		if bias != 0 {
			params = append(params, "logit_bias")
			break
		}
	}
	if req.N != nil && *req.N > 1 {
		params = append(params, "n")
	}
	for _, name := range []string{"prediction", "web_search_options", "data_sources", "user_security_context"} {
		if raw := req.Extra[name]; len(raw) > 0 && string(raw) != "null" {
			params = append(params, name)
		}
	}
	return params
}

// ChatRoute identifies a translation whose omitted parameters must also be
// reported on cache hits. The empty route carries no provider-specific notes.
type ChatRoute string

const (
	RouteResponses ChatRoute = "responses"
	RouteGemini    ChatRoute = "gemini"
)

// HasNonDirectCallerPolicy distinguishes an absent or direct-only setting
// from a caller restriction a direct-only provider cannot enforce.
func (t Tool) HasNonDirectCallerPolicy() bool {
	return t.AllowedCallers != nil && (len(t.AllowedCallers) != 1 || t.AllowedCallers[0] != "direct")
}

// GeminiOmittedParams names unenforceable restrictions, never caller values.
func GeminiOmittedParams(req *ChatCompletionRequest) []string {
	params, _ := GeminiToolPolicyWarning(req)
	return params
}

// GeminiToolPolicyWarning returns only setting keys and affected function names,
// never the declarations, schema, or caller policy values.
func GeminiToolPolicyWarning(req *ChatCompletionRequest) (params, names []string) {
	if req == nil {
		return nil, nil
	}
	tools := req.Tools
	allowed, err := ParseAllowedToolsChoice(req.ToolChoice)
	if err != nil {
		return nil, nil
	}
	if allowed != nil {
		tools, err = allowed.Filter(tools)
		if err != nil {
			return nil, nil
		}
	} else if named, ok := namedToolChoice(req.ToolChoice); ok {
		filtered := make([]Tool, 0, 1)
		for _, tool := range tools {
			if tool.IsFunction() && tool.Function.Name == named {
				filtered = append(filtered, tool)
			}
		}
		tools = filtered
	}
	var parallel, callers bool
	// parallel_tool_calls=false, or the same restriction on a provider-native
	// tool_choice object (disable_parallel_tool_use), which Gemini cannot enforce.
	restrictsParallel := (req.ParallelToolCalls != nil && !*req.ParallelToolCalls) || nativeDisablesParallel(req.ToolChoice)
	if restrictsParallel && len(tools) > 0 {
		// NONE already permits zero calls, satisfying the restriction.
		if !toolChoiceIsNone(req.ToolChoice) {
			parallel = true
			params = append(params, "parallel_tool_calls")
		}
	}
	// Gemini's AUTO (including the default) can be upgraded to VALIDATED
	// only for an all-strict set, including zero-argument functions. ANY enforces schemas
	// already, and NONE allows no call.
	auto := len(req.ToolChoice) == 0 || strings.TrimSpace(string(req.ToolChoice)) == "null" || toolChoiceIsAuto(req.ToolChoice) || (allowed != nil && allowed.Mode == "auto")
	var notValidated, droppedStrict bool
	for _, tool := range tools {
		if tool.IsFunction() && (tool.Function.Strict == nil || !*tool.Function.Strict) {
			notValidated = true
			break
		}
	}
	for _, tool := range tools {
		if !tool.IsFunction() {
			continue
		}
		restricted := tool.HasNonDirectCallerPolicy()
		strict := auto && notValidated && tool.Function.Strict != nil && *tool.Function.Strict
		if parallel || restricted || strict {
			names = append(names, tool.Function.Name)
		}
		droppedStrict = droppedStrict || strict
		callers = callers || restricted
	}
	if callers {
		params = append(params, "allowed_callers")
	}
	if droppedStrict {
		params = append(params, "strict")
	}
	return params, names
}

// namedToolChoice returns the function name selected by an explicit single-tool
// choice (OpenAI {"type":"function","function":{"name":"X"}} or
// {"type":"function","name":"X"}, or Anthropic {"type":"tool","name":"X"}).
func namedToolChoice(raw json.RawMessage) (string, bool) {
	if len(raw) == 0 {
		return "", false
	}
	var obj struct {
		Type     string `json:"type"`
		Name     string `json:"name"`
		Function struct {
			Name string `json:"name"`
		} `json:"function"`
	}
	if json.Unmarshal(raw, &obj) != nil {
		return "", false
	}
	if obj.Name != "" && obj.Function.Name != "" && obj.Name != obj.Function.Name {
		return "", false
	}
	switch obj.Type {
	case "function":
		if obj.Function.Name != "" {
			return obj.Function.Name, true
		}
		if obj.Name != "" {
			return obj.Name, true
		}
	case "tool":
		if obj.Name != "" {
			return obj.Name, true
		}
	}
	return "", false
}

// toolChoiceIsNone reports "none" and the provider-native {"type":"none"}.
func toolChoiceIsNone(raw json.RawMessage) bool {
	var choice string
	if json.Unmarshal(raw, &choice) == nil {
		return choice == "none"
	}
	var obj struct {
		Type string `json:"type"`
	}
	return json.Unmarshal(raw, &obj) == nil && obj.Type == "none"
}

// toolChoiceIsAuto reports "auto" and the provider-native {"type":"auto"},
// both of which Gemini receives as AUTO.
func toolChoiceIsAuto(raw json.RawMessage) bool {
	var choice string
	if json.Unmarshal(raw, &choice) == nil {
		return choice == "auto"
	}
	var obj struct {
		Type string `json:"type"`
	}
	return json.Unmarshal(raw, &obj) == nil && obj.Type == "auto"
}

// nativeDisablesParallel reports a provider-native tool_choice object (auto,
// any or tool) that carries disable_parallel_tool_use=true.
func nativeDisablesParallel(raw json.RawMessage) bool {
	var obj struct {
		Type                   string `json:"type"`
		DisableParallelToolUse bool   `json:"disable_parallel_tool_use"`
	}
	if json.Unmarshal(raw, &obj) != nil || !obj.DisableParallelToolUse {
		return false
	}
	switch obj.Type {
	case "auto", "any", "tool":
		return true
	}
	return false
}

// RouteNotes formats fresh provider parameter names for the ingress dialect:
// chat callers get <name>_unsupported; translated callers get the bare name.
func RouteNotes(req *ChatCompletionRequest, params []string) []string {
	if req != nil && req.TranslatedFrom == "" {
		for i := range params {
			params[i] += "_unsupported"
		}
	}
	return params
}

// responsesStopSet reports whether a chat stop value names at least one sequence.
func responsesStopSet(raw json.RawMessage) bool {
	var one string
	if json.Unmarshal(raw, &one) == nil {
		return one != ""
	}
	var many []string
	if json.Unmarshal(raw, &many) == nil {
		for _, s := range many {
			if s != "" {
				return true
			}
		}
		return false
	}
	return len(raw) > 0 && string(raw) != "null"
}

// SetRouteDrops records route as the serving attempt's provider-route
// notes and rebuilds the request's translation_drops metadata from the
// translator's notes followed by these, deduplicated and without empty names.
// It returns the joined notes, or "" when there are none. Notes are rebuilt
// from these trusted lists only, never from headers or caller metadata.
func (rc *RequestContext) SetRouteDrops(route []string) string {
	var drops []string
	seen := make(map[string]bool)
	for _, group := range [][]string{rc.TranslationDrops, route} {
		for _, drop := range group {
			if drop != "" && !seen[drop] {
				seen[drop] = true
				drops = append(drops, drop)
			}
		}
	}
	if len(drops) == 0 {
		delete(rc.Metadata, "translation_drops")
		return ""
	}
	if rc.Metadata == nil {
		rc.Metadata = make(map[string]string)
	}
	joined := strings.Join(drops, ",")
	rc.Metadata["translation_drops"] = joined
	return joined
}
