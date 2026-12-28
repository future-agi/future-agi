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
	msgToolFunctionUnnamed   = "function tool declaration requires a non-empty name"
	msgToolStrictMixed       = "cohere cannot enforce mixed strict and non-strict tools"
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
	NoCustomTools:  true,
}

// LackedTool is the refusal of a request whose choice needs a custom tool, which Cohere
// does not have.
func (p *Provider) LackedTool(req *models.ChatCompletionRequest) error {
	_, err := prepareToolPolicy(req)
	return common.LackedTool(err)
}

// prepareToolPolicy validates the request's tool_choice and returns an
// independent request whose ToolChoice is nil (auto, or none on a model that
// does not take the field), "none" or "required", and whose Tools hold only
// the functions the model may call. Any shape that
// cannot be honoured is refused with a 400 before any upstream work.
func prepareToolPolicy(req *models.ChatCompletionRequest) (*models.ChatCompletionRequest, error) {
	if err := common.RefuseCustomChoice("cohere", req); err != nil {
		return nil, err
	}
	for _, t := range req.Tools {
		if t.Type == "function" && strings.TrimSpace(t.Function.Name) == "" {
			return nil, models.ErrToolRefusal("invalid_tool_policy", msgToolFunctionUnnamed)
		}
	}
	work := *req
	mode, name, singleCall, ok := parseToolChoice(req.ToolChoice)
	switch {
	case ok && mode == "none":
		// No tool may be called, so a single-call limit is already satisfied.
		work.ParallelToolCalls = nil
	case ok && singleCall:
		// A native choice's disable_parallel_tool_use is the same single-call
		// limit as parallel_tool_calls=false, which Cohere cannot carry: it
		// gets the same refusal from the shared check.
		parallel := false
		work.ParallelToolCalls = &parallel
	}
	if ok && mode == "named" {
		// Only the named function is declared upstream, so only its caller
		// restriction must be enforceable: no caller can reach the others.
		work.Tools = namedFunctions(req.Tools, name)
	}
	prepared, err := common.PrepareDirectToolPolicy(&work, toolPolicySupport)
	if err != nil {
		return nil, err
	}
	mode, _, _, ok = parseToolChoice(prepared.ToolChoice)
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
		if len(prepared.Tools) == 0 {
			return nil, models.ErrToolRefusal("invalid_tool_choice", msgToolChoiceUndeclared)
		}
		prepared.ToolChoice = json.RawMessage(`"required"`)
	default:
		prepared.ToolChoice = nil
	}
	if mode != "none" && hasMixedStrictTools(prepared.Tools) {
		return nil, models.ErrToolRefusal("unsupported_tool_policy", msgToolStrictMixed)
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

// namedFunctions returns the declared functions called name, with or without
// an explicit "type" (models.Tool.IsFunction).
func namedFunctions(tools []models.Tool, name string) []models.Tool {
	var only []models.Tool
	for _, t := range tools {
		if t.IsFunction() && t.Function.Name == name {
			only = append(only, t)
		}
	}
	return only
}

// hasFunctionTool reports a declared function, with or without an explicit
// "type" (models.Tool.IsFunction), as translateRequest sends it.
func hasFunctionTool(tools []models.Tool) bool {
	for _, t := range tools {
		if t.IsFunction() {
			return true
		}
	}
	return false
}

// hasMixedStrictTools reports whether callable function declarations mix strict
// and non-strict schemas. Cohere v2 supports strict_tools only at request
// scope, so a mixed set cannot enforce strictness without silently dropping it.
func hasMixedStrictTools(tools []models.Tool) bool {
	hasStrict, hasNonStrict := false, false
	for _, tool := range tools {
		if !tool.IsFunction() {
			continue
		}
		if tool.Function.Strict != nil && *tool.Function.Strict {
			hasStrict = true
		} else {
			hasNonStrict = true
		}
		if hasStrict && hasNonStrict {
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
// {"type":"any"}, {"type":"auto"} and {"type":"none"}. singleCall reports a
// native auto, any or tool object carrying disable_parallel_tool_use=true; the
// flag is decoded with the object, so a value that is not a boolean makes the
// whole choice invalid rather than absent.
func parseToolChoice(raw json.RawMessage) (mode, name string, singleCall, ok bool) {
	raw = bytes.TrimSpace(raw)
	if len(raw) == 0 || string(raw) == "null" {
		return "", "", false, true
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		switch s {
		case "auto":
			return "", "", false, true
		case "none":
			return "none", "", false, true
		case "required":
			return "required", "", false, true
		}
		return "", "", false, false
	}
	var obj struct {
		Type                   string                `json:"type"`
		Name                   string                `json:"name"`
		DisableParallelToolUse models.ToolChoiceBool `json:"disable_parallel_tool_use"`
		Function               *struct {
			Name string `json:"name"`
		} `json:"function"`
	}
	if json.Unmarshal(raw, &obj) != nil {
		return "", "", false, false
	}
	switch obj.Type {
	case "auto":
		return "", "", bool(obj.DisableParallelToolUse), true
	case "none":
		return "none", "", false, true
	case "any":
		return "required", "", bool(obj.DisableParallelToolUse), true
	case "function", "tool":
		fn := obj.Name
		if obj.Function != nil && obj.Function.Name != "" {
			if fn != "" && fn != obj.Function.Name {
				return "", "", false, false
			}
			fn = obj.Function.Name
		}
		if fn == "" {
			return "", "", false, false
		}
		return "named", fn, obj.Type == "tool" && bool(obj.DisableParallelToolUse), true
	}
	return "", "", false, false
}
