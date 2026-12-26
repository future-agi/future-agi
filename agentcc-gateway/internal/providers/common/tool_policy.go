package common

import (
	"encoding/json"
	"errors"
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ToolPolicySupport describes the controls a translating adapter can carry.
// Unsupported restrictions must fail before any upstream work, not default to auto.
type ToolPolicySupport struct {
	Provider               string
	ParallelCalls          bool
	RequiredChoice         bool
	NamedChoice            bool
	NoneChoice             bool
	StructuredAllowedTools bool
	NoCustomTools          bool // it gets the request without them
}

// RefuseCustomTools refuses a request with a custom tool (OpenAI's tools that take
// free text) or with a call of one in its history (RefuseCustomCalls), for a provider that
// refuses such a tool itself, in words that do not say why. Another provider without such
// tools gets the request without them, and the answer names them (models.OmittedParams).
//
// Only a tool that would be sent counts: allowed_tools can leave the custom ones out.
func RefuseCustomTools(provider string, req *models.ChatCompletionRequest) error {
	tools := req.Tools
	if allowed, err := models.ParseAllowedToolsChoice(req.ToolChoice); err == nil && allowed != nil {
		if kept, err := allowed.Filter(tools); err == nil {
			tools = kept
		}
	}
	if models.HasCustomTool(tools) {
		return ErrNoCustomTools(provider)
	}
	return RefuseCustomCalls(provider, req)
}

// RefuseCustomCalls refuses a request with a call of a custom tool in its history, for a
// provider that has no form for it and refuses a call without a name.
func RefuseCustomCalls(provider string, req *models.ChatCompletionRequest) error {
	if slices.ContainsFunc(req.Messages, func(m models.Message) bool {
		return slices.ContainsFunc(m.ToolCalls, models.ToolCall.IsCustom)
	}) {
		return ErrNoCustomTools(provider)
	}
	return nil
}

// LackedTool is err when it is ErrNoCustomTools, else nil: any other refusal is the
// adapter's to make when it is asked.
func LackedTool(err error) error {
	var refusal *models.APIError
	if errors.As(err, &refusal) && refusal.LacksTool() {
		return refusal
	}
	return nil
}

// OnlyCustomTools reports whether tools, those that the model may call, are all custom.
func OnlyCustomTools(tools []models.Tool) bool {
	return len(tools) > 0 && !slices.ContainsFunc(tools, func(t models.Tool) bool { _, custom := t.Custom(); return !custom })
}

// ErrNoCustomTools is the refusal of a request that cannot go to provider without its
// custom tools.
func ErrNoCustomTools(provider string) *models.APIError {
	return models.ErrProviderLacksTool("unsupported_tool",
		provider+" has no custom tools (tools that take free text). Offer a function tool instead, or use an OpenAI model.")
}

// PrepareDirectToolPolicy returns an independent request for adapters whose
// functions can only be called directly. Anthropic caller contexts cannot be
// expressed there, even when an OpenAI-compatible upstream ignores unknown fields.
func PrepareDirectToolPolicy(req *models.ChatCompletionRequest, support ToolPolicySupport) (*models.ChatCompletionRequest, error) {
	out := *req
	out.Tools = append([]models.Tool(nil), req.Tools...)
	for i, tool := range out.Tools {
		if tool.AllowedCallers != nil {
			if len(tool.AllowedCallers) != 1 || tool.AllowedCallers[0] != "direct" {
				return nil, models.ErrToolRefusal("unsupported_tool_policy", support.Provider+" cannot enforce allowed_callers")
			}
			out.Tools[i].AllowedCallers = nil
		}
	}
	allowed, err := models.ParseAllowedToolsChoice(req.ToolChoice)
	if err != nil {
		return nil, models.ErrToolRefusal("invalid_tool_choice", err.Error())
	}
	if allowed != nil {
		out.Tools, err = allowed.Filter(out.Tools)
		if err != nil {
			return nil, models.ErrToolRefusal("invalid_tool_choice", err.Error())
		}
		if support.NoCustomTools && OnlyCustomTools(out.Tools) {
			return nil, ErrNoCustomTools(support.Provider)
		}
		out.ToolChoice, _ = json.Marshal(allowed.Mode)
	}
	var choice string
	if len(out.ToolChoice) > 0 && string(out.ToolChoice) != "null" {
		if json.Unmarshal(out.ToolChoice, &choice) == nil {
			switch choice {
			case "none":
				// These adapters can omit declarations, unlike Anthropic message history
				// which may depend on earlier tool_use declarations remaining present.
				if !support.NoneChoice {
					out.Tools = nil
					out.ToolChoice = nil
				}
			case "auto":
			case "required":
				if !support.RequiredChoice {
					return nil, models.ErrToolRefusal("unsupported_tool_policy", support.Provider+" cannot enforce required tool_choice")
				}
			default:
				return nil, models.ErrToolRefusal("invalid_tool_choice", "unsupported tool_choice mode")
			}
		} else if !support.NamedChoice {
			return nil, models.ErrToolRefusal("unsupported_tool_policy", support.Provider+" cannot enforce named tool_choice")
		}
	}
	if !support.ParallelCalls && req.ParallelToolCalls != nil && !*req.ParallelToolCalls && len(out.Tools) > 0 {
		return nil, models.ErrToolRefusal("unsupported_tool_policy", support.Provider+" cannot enforce parallel_tool_calls=false")
	}
	if allowed != nil && support.StructuredAllowedTools {
		// The adapter can carry the validated subset and mode together on the wire.
		out.ToolChoice = req.ToolChoice
	}
	return &out, nil
}
