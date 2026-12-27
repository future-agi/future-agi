package models

import (
	"encoding/json"
	"maps"
	"slices"
)

// How much a model shall reason is said in other words by each API: output_config.effort in
// Anthropic's, thinkingLevel in Gemini's, reasoning_effort in chat completions. A client of
// the first two that is answered by another vendor's model used to lose it without a word.
// Its request keeps the level in Effort, beside what is sent, and each attempt decides for
// its provider and model whether it is sent (server/added_parts.go), as it does for the
// schema of an answer.

// EffortLevels are the words of chat completions for more and more reasoning. "none" is not
// among them: it turns reasoning off, and neither API has a level for that.
var EffortLevels = []string{"minimal", "low", "medium", "high", "xhigh", "max"}

const reasoningEffort = "reasoning_effort"

// EffortPlace is what an API of OpenAI's form does with a reasoning_effort beside the rest
// of a request.
type EffortPlace struct {
	Takes    bool // its pages have the field, for this model and beside the rest
	AnyLevel bool // it takes every level and puts it in the model's words itself
	NoMax    bool // it can refuse "max" at the endpoint to which the request goes
	Moves    bool // the request goes to the Responses API because of it
}

// EffortPart names the level of a Messages client that was left out, as the translators
// name a field that has no place.
const EffortPart = "effort_unsupported"

// WithEffort is req with a level of reasoning as chat completions write it.
func WithEffort(req *ChatCompletionRequest, level string) *ChatCompletionRequest {
	with := *req
	if with.Extra = maps.Clone(req.Extra); with.Extra == nil {
		with.Extra = map[string]json.RawMessage{}
	}
	with.Extra[reasoningEffort], _ = json.Marshal(level)
	return &with
}

// WithoutEffort is r as it went out before: without the level that a translated client asks
// for. A chat client's own reasoning_effort is not touched.
func (r *ChatCompletionRequest) WithoutEffort() *ChatCompletionRequest {
	if !r.SendsAskedEffort() {
		return r
	}
	without := *r
	without.Extra = maps.Clone(r.Extra)
	delete(without.Extra, reasoningEffort)
	return &without
}

// SendsAskedEffort reports whether req goes out with the level that its translated client
// asks for.
func (r *ChatCompletionRequest) SendsAskedEffort() bool {
	return r.Effort != "" && len(r.Extra[reasoningEffort]) > 0
}

// NameEffort is parts, the parts that req goes out without, with its effort among them when
// that is so. A Gemini client reads the name of its own field.
func NameEffort(req *ChatCompletionRequest, parts []string) []string {
	name := EffortPart
	if req.TranslatedFrom == "google" {
		name = "thinking_config_unsupported"
	}
	parts = slices.DeleteFunc(slices.Clone(parts), func(part string) bool { return part == name })
	if req.Effort == "" || req.SendsAskedEffort() {
		return parts
	}
	return append(parts, name)
}
