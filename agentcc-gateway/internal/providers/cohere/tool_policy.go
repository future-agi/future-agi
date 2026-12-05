package cohere

import (
	"bytes"
	"encoding/json"
	"regexp"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// Messages are constant on purpose: a refusal never repeats caller-supplied
// text such as a function name or an unknown tool_choice value.
const (
	msgToolChoiceUnsupported = "tool_choice is not supported"
	msgToolChoiceNoTools     = "tool_choice requires at least one declared function tool"
	msgToolChoiceModel       = "cohere cannot enforce a required or named tool_choice on this model"
	msgToolChoiceUndeclared  = "tool_choice names a function that is not declared in tools"
)

// toolPolicySupport is what the Cohere v2 chat API can carry: tool_choice
// "REQUIRED" (the model must call a tool), on models that accept the field.
// Cohere has no field that names one function, so a named choice is carried by
// declaring only that function and requiring a call. A none choice is sent as
// "NONE" on those models and carried by declaring no tools on any other model.
// Parallel calls cannot be limited.
var toolPolicySupport = common.ToolPolicySupport{
	Provider:       "cohere",
	ParallelCalls:  false,
	RequiredChoice: true,
	NamedChoice:    true,
	NoneChoice:     true,
}

// prepareToolPolicy validates the request's tool_choice and returns an
// independent request whose ToolChoice is nil (auto, or none on a model that
// does not take the field), "none" or "required", and whose Tools hold only
// the functions the model may call. Any shape that
// cannot be honoured is refused with a 400 before any upstream work.
func prepareToolPolicy(req *models.ChatCompletionRequest) (*models.ChatCompletionRequest, error) {
	work := *req
	if mode, _, ok := parseToolChoice(req.ToolChoice); ok && mode == "none" {
		// No tool may be called, so a single-call limit is already satisfied.
		work.ParallelToolCalls = nil
	}
	prepared, err := common.PrepareDirectToolPolicy(&work, toolPolicySupport)
	if err != nil {
		return nil, err
	}
	mode, name, ok := parseToolChoice(prepared.ToolChoice)
	if !ok {
		return nil, models.ErrToolRefusal("invalid_tool_choice", msgToolChoiceUnsupported)
	}
	switch mode {
	case "none":
		if modelSupportsToolChoice(prepared.Model) {
			prepared.ToolChoice = json.RawMessage(`"none"`)
		} else {
			// The model is not known to accept tool_choice: no tool is
			// declared and no field is sent.
			prepared.Tools = nil
			prepared.ToolChoice = nil
		}
	case "required":
		if !modelSupportsToolChoice(prepared.Model) {
			return nil, models.ErrToolRefusal("unsupported_tool_policy", msgToolChoiceModel)
		}
		if !hasFunctionTool(prepared.Tools) {
			return nil, models.ErrToolRefusal("invalid_tool_choice", msgToolChoiceNoTools)
		}
		prepared.ToolChoice = json.RawMessage(`"required"`)
	case "named":
		if !modelSupportsToolChoice(prepared.Model) {
			return nil, models.ErrToolRefusal("unsupported_tool_policy", msgToolChoiceModel)
		}
		var only []models.Tool
		for _, t := range prepared.Tools {
			if t.Type == "function" && t.Function.Name == name {
				only = append(only, t)
			}
		}
		if len(only) == 0 {
			return nil, models.ErrToolRefusal("invalid_tool_choice", msgToolChoiceUndeclared)
		}
		prepared.Tools = only
		prepared.ToolChoice = json.RawMessage(`"required"`)
	default:
		prepared.ToolChoice = nil
	}
	return prepared, nil
}

// toolChoiceModelPattern positively names the Cohere model families that
// accept the tool_choice field (Command R7B and newer: command-r7b, command-a,
// command-a-plus, as listed in internal/modeldb/litellm.json), each alone or
// with the catalog's MM-YYYY date suffix. Nothing else matches: an unknown,
// aliased or fine-tuned name, or a capable id with any other suffix, is treated
// as not supporting the field.
var toolChoiceModelPattern = regexp.MustCompile(`^(command-r7b|command-a|command-a-plus)(-[0-9]{2}-[0-9]{4})?$`)

// modelSupportsToolChoice reports whether a Cohere model id (with or without a
// provider prefix) is positively known to accept tool_choice.
func modelSupportsToolChoice(model string) bool {
	return toolChoiceModelPattern.MatchString(strings.ToLower(resolveModelName(model)))
}

func hasFunctionTool(tools []models.Tool) bool {
	for _, t := range tools {
		if t.Type == "function" {
			return true
		}
	}
	return false
}

// parseToolChoice classifies a tool_choice value as "" (auto or absent),
// "none", "required" or "named" (with the function name). ok is false for
// every other shape. Accepted forms: the strings auto, none and required;
// the nested {"type":"function","function":{"name":X}}, the flat
// {"type":"function","name":X}, and the native {"type":"tool","name":X},
// {"type":"any"}, {"type":"auto"} and {"type":"none"}.
func parseToolChoice(raw json.RawMessage) (mode, name string, ok bool) {
	raw = bytes.TrimSpace(raw)
	if len(raw) == 0 || string(raw) == "null" {
		return "", "", true
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		switch s {
		case "auto":
			return "", "", true
		case "none":
			return "none", "", true
		case "required":
			return "required", "", true
		}
		return "", "", false
	}
	var obj struct {
		Type     string `json:"type"`
		Name     string `json:"name"`
		Function *struct {
			Name string `json:"name"`
		} `json:"function"`
	}
	if json.Unmarshal(raw, &obj) != nil {
		return "", "", false
	}
	switch obj.Type {
	case "auto":
		return "", "", true
	case "none":
		return "none", "", true
	case "any":
		return "required", "", true
	case "function", "tool":
		fn := obj.Name
		if obj.Function != nil && obj.Function.Name != "" {
			if fn != "" && fn != obj.Function.Name {
				return "", "", false
			}
			fn = obj.Function.Name
		}
		if fn == "" {
			return "", "", false
		}
		return "named", fn, true
	}
	return "", "", false
}
