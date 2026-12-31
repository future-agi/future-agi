package models

import (
	"encoding/json"
	"math"
	"slices"
	"strings"
)

// chatParam is a setting of a chat request that not every provider has a field
// for. set reports whether it asks for something: a value that changes nothing
// (a zero penalty, logprobs false, an empty stop, n of 1) does not.
type chatParam struct {
	name string
	set  func(*ChatCompletionRequest) bool
}

// chatParams holds these settings in the order in which they are reported.
var chatParams = []chatParam{
	// 1 is what a model does without them.
	{"temperature", func(r *ChatCompletionRequest) bool { return r.Temperature != nil && *r.Temperature != 1 }},
	{"top_p", func(r *ChatCompletionRequest) bool { return r.TopP != nil && *r.TopP != 1 }},
	{"stop", func(r *ChatCompletionRequest) bool { return responsesStopSet(r.Stop) }},
	{"seed", func(r *ChatCompletionRequest) bool { return r.Seed != nil }},
	{"logprobs", func(r *ChatCompletionRequest) bool { return r.Logprobs != nil && *r.Logprobs }},
	{"top_logprobs", func(r *ChatCompletionRequest) bool { return r.TopLogprobs != nil && *r.TopLogprobs > 0 }},
	{"frequency_penalty", func(r *ChatCompletionRequest) bool { return r.FrequencyPenalty != nil && *r.FrequencyPenalty != 0 }},
	{"presence_penalty", func(r *ChatCompletionRequest) bool { return r.PresencePenalty != nil && *r.PresencePenalty != 0 }},
	{"logit_bias", func(r *ChatCompletionRequest) bool {
		for _, bias := range r.LogitBias {
			if bias != 0 {
				return true
			}
		}
		return false
	}},
	{"n", func(r *ChatCompletionRequest) bool { return r.N != nil && *r.N > 1 }},
	{"prediction", extraSet("prediction")},
	{"web_search_options", extraSet("web_search_options")},
	{"data_sources", extraSet("data_sources")},                   // Azure's
	{"user_security_context", extraSet("user_security_context")}, // Azure's
	{"response_format", func(r *ChatCompletionRequest) bool {
		return r.ResponseFormat != nil && r.ResponseFormat.Type == "json_object"
	}},
	{"json_schema", func(r *ChatCompletionRequest) bool {
		return r.ResponseFormat != nil && r.ResponseFormat.Type == "json_schema"
	}},
	{"reasoning_effort", extraSet("reasoning_effort")},
	{"thinking", extraSet("thinking")},
	{"thinking_budget", extraSet("thinking_budget")},
	{"verbosity", extraSet("verbosity")},
	{"top_k", extraNumber("top_k", 0)},
	{"min_p", extraNumber("min_p", 0)},
	{"repetition_penalty", extraNumber("repetition_penalty", 1)},
	{"reasoning", extraSet("reasoning")},
	{"service_tier", func(r *ChatCompletionRequest) bool {
		return r.ServiceTier != "" && r.ServiceTier != "auto" && r.ServiceTier != "default"
	}},
	{"custom_tools", func(r *ChatCompletionRequest) bool {
		return HasCustomTool(r.Tools)
	}},
	{"parallel_tool_calls", func(r *ChatCompletionRequest) bool {
		return r.ParallelToolCalls != nil && !*r.ParallelToolCalls && len(r.Tools) > 0 && !toolChoiceIsNone(r.ToolChoice)
	}},
	{"functions", offersOlderFunctions},
	{"is_error", func(r *ChatCompletionRequest) bool {
		return slices.ContainsFunc(r.Messages, func(m Message) bool { return m.IsError })
	}},
	{"input_audio", hasPart("input_audio")},
	{"file", hasPart("file")},
	{"image", hasPart("image_url")},
	{"cache_control", hasCacheMarks},
}

// offersOlderFunctions reports whether r offers functions in the field from before tools. A
// function_call beside it is nothing without them.
func offersOlderFunctions(r *ChatCompletionRequest) bool {
	var functions []json.RawMessage
	return extraSet("functions")(r) && (json.Unmarshal(r.Extra["functions"], &functions) != nil || len(functions) > 0)
}

func hasPart(kind string) func(*ChatCompletionRequest) bool {
	return func(r *ChatCompletionRequest) bool {
		return slices.ContainsFunc(r.Messages, func(m Message) bool {
			return slices.ContainsFunc(m.ParsedContent().Parts, func(p ContentPartSummary) bool { return p.Type == kind })
		})
	}
}

func extraSet(name string) func(*ChatCompletionRequest) bool {
	return func(r *ChatCompletionRequest) bool {
		raw := r.Extra[name]
		return len(raw) > 0 && string(raw) != "null" && string(raw) != `""`
	}
}

// extraNumber is extraSet for a number that does nothing when it is neutral.
func extraNumber(name string, neutral float64) func(*ChatCompletionRequest) bool {
	set := extraSet(name)
	return func(r *ChatCompletionRequest) bool {
		var value float64
		return set(r) && (json.Unmarshal(r.Extra[name], &value) != nil || value != neutral)
	}
}

// omittedParams is the one support table: for each route, the settings its
// translation has no place for. It serves the notes of a dispatch and those of
// a response-cache hit, which reports about the request it answers.
var omittedParams = map[ChatRoute]map[string]bool{
	RouteResponses: names("stop", "seed", "logprobs", "top_logprobs", "frequency_penalty", "presence_penalty", "logit_bias", "n",
		"prediction", "web_search_options", "data_sources", "user_security_context", "is_error", "image", "cache_control"),
	RouteChat: names("is_error", "image", "cache_control"),
	RouteMessages: names("temperature", "top_p", "json_schema", "n", "top_k", "min_p", "repetition_penalty", "reasoning", "seed", "logprobs", "top_logprobs", "frequency_penalty", "presence_penalty", "logit_bias",
		"prediction", "web_search_options", "response_format", "reasoning_effort", "thinking", "thinking_budget", "verbosity", "service_tier", "input_audio", "functions", "is_error", "image", "cache_control"),
	RouteMiniMax: names("json_schema", "n", "top_k", "min_p", "repetition_penalty", "reasoning", "seed", "logprobs", "top_logprobs", "frequency_penalty", "presence_penalty", "logit_bias",
		"prediction", "web_search_options", "response_format", "thinking_budget", "verbosity", "service_tier", "input_audio", "functions", "is_error", "image", "cache_control"),
	RouteBedrock: names("n", "top_k", "min_p", "repetition_penalty", "reasoning", "seed", "logprobs", "top_logprobs", "frequency_penalty", "presence_penalty", "logit_bias",
		"prediction", "web_search_options", "response_format", "reasoning_effort", "thinking", "thinking_budget", "verbosity", "service_tier", "input_audio", "functions", "is_error", "image", "cache_control",
		"custom_tools"),
	RouteGemini: names("n", "top_k", "min_p", "repetition_penalty", "reasoning", "seed", "logprobs", "top_logprobs", "frequency_penalty", "presence_penalty", "logit_bias",
		"prediction", "web_search_options", "thinking", "verbosity", "service_tier", "functions", "is_error", "image", "cache_control", "custom_tools"),
	RouteCohere: names("n", "top_k", "min_p", "repetition_penalty", "reasoning", "seed", "logprobs", "top_logprobs", "frequency_penalty", "presence_penalty", "logit_bias",
		"prediction", "web_search_options", "json_schema", "reasoning_effort", "thinking", "thinking_budget", "verbosity", "service_tier",
		"parallel_tool_calls", "functions", "is_error", "input_audio", "file", "image", "cache_control", "custom_tools"),
	RouteAccount: names("n", "functions", "file", "custom_tools"),
}

// someSent holds the settings on a route's list of which the provider takes some
// values: whether this request's value is sent nevertheless.
var someSent = map[ChatRoute]map[string]func(*ChatCompletionRequest) bool{
	RouteMessages: {"json_schema": claudeTakesSchema,
		"reasoning_effort": func(r *ChatCompletionRequest) bool { return ClaudeEffort(r) != "" }},
	RouteMiniMax: {"json_schema": claudeTakesSchema},
	RouteBedrock: {"reasoning_effort": func(r *ChatCompletionRequest) bool { return BedrockClaudeEffort(r) != "" }},
	RouteCohere:  {"json_schema": func(r *ChatCompletionRequest) bool { return CohereAnswerSchema(r) != nil }, "seed": CohereTakesSeed},
	RouteGemini:  {"seed": GeminiTakesSeed},
}

// CohereTakesSeed is false for a negative seed, which Cohere refuses:
// https://docs.cohere.com/reference/chat
func CohereTakesSeed(r *ChatCompletionRequest) bool {
	return !r.AsBefore && r.Seed != nil && *r.Seed >= 0
}

// GeminiTakesSeed is false for a seed that is no 32-bit number, which Gemini
// refuses: https://ai.google.dev/api/generate-content (generationConfig.seed)
func GeminiTakesSeed(r *ChatCompletionRequest) bool {
	return !r.AsBefore && r.Seed != nil && *r.Seed >= math.MinInt32 && *r.Seed <= math.MaxInt32
}

func claudeTakesSchema(r *ChatCompletionRequest) bool { return ClaudeAnswerSchema(r) != nil }

func names(list ...string) map[string]bool {
	set := make(map[string]bool, len(list))
	for _, name := range list {
		set[name] = true
	}
	return set
}

// OmittedParams names the settings of req that route has no place for. It
// returns names from the table only, never a caller's text.
func OmittedParams(route ChatRoute, req *ChatCompletionRequest) []string {
	omitted := omittedParams[route]
	if req == nil || omitted == nil {
		return nil
	}
	req = asRead(route, req)
	var params []string
	for _, param := range chatParams {
		if sent := someSent[route][param.name]; sent != nil && sent(req) {
			continue
		}
		left := omitted[param.name] && param.set(req)
		switch param.name { // these depend on the route and on the form
		case "temperature", "top_p": // on the model
			left = left && !ClaudeTakesSampling(req.Model)
		case "is_error":
			left = left && !takesErrorMark(route, req)
		case "image":
			left = left && partsLeft(route, req, "image_url") > 0
		case "file", "input_audio":
			left = left || partsLeft(route, req, param.name) > 0 || param.name == "file" && fileLinksLeft(route, req)
		case "cache_control":
			left = left && leavesCacheMarks(route, req)
		}
		if left {
			params = append(params, param.name)
		}
	}
	return params
}

// ResponsesOmittedParams names the chat parameters set on req that the
// Responses route omits.
func ResponsesOmittedParams(req *ChatCompletionRequest) []string {
	return OmittedParams(RouteResponses, req)
}

// ChatRoute identifies a translation whose omitted parameters must also be
// reported on cache hits. The empty route carries no provider-specific notes.
type ChatRoute string

const (
	RouteResponses ChatRoute = "responses"
	// RouteChat is chat completions for a request that came in another dialect.
	RouteChat   ChatRoute = "chat"
	RouteGemini ChatRoute = "gemini"
	// RouteMessages is Anthropic's Messages API; RouteMiniMax the same API at
	// MiniMax, which is sent the caller's thinking settings.
	RouteMessages ChatRoute = "messages"
	RouteMiniMax  ChatRoute = "minimax"
	RouteBedrock  ChatRoute = "bedrock"
	RouteCohere   ChatRoute = "cohere"
	// RouteAccount is a connected subscription account.
	RouteAccount ChatRoute = "account"
)

// HasNonDirectCallerPolicy distinguishes an absent or direct-only setting
// from a caller restriction a direct-only provider cannot enforce.
func (t Tool) HasNonDirectCallerPolicy() bool {
	return t.AllowedCallers != nil && (len(t.AllowedCallers) != 1 || t.AllowedCallers[0] != "direct")
}

// GeminiOmittedParams names unenforceable restrictions on the tools and the
// settings that the translation leaves out, never caller values.
func GeminiOmittedParams(req *ChatCompletionRequest) []string {
	params, _ := GeminiToolPolicyWarning(req)
	params = append(params, OmittedParams(RouteGemini, req)...)
	if req != nil && slices.ContainsFunc(req.Tools, func(t Tool) bool {
		_, missing := req.GeminiTool(t.Function.Parameters)
		return t.IsFunction() && missing
	}) {
		params = append(params, "tool_schema")
	}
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
	} else if named, ok := NamedToolChoice(req.ToolChoice); ok {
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

// NamedToolChoice returns the function name selected by an explicit single-tool
// choice (OpenAI {"type":"function","function":{"name":"X"}} or
// {"type":"function","name":"X"}, or Anthropic {"type":"tool","name":"X"}).
func NamedToolChoice(raw json.RawMessage) (string, bool) {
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
