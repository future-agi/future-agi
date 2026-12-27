package models

import (
	"encoding/json"
	"slices"
	"strings"
)

// ClaudeEffort is the output_config.effort that a chat request's
// reasoning_effort becomes on a Claude model, and "" when it asks for none, for
// a level that the model does not have, or for any level on a model without
// effort. Claude has no level below low, so minimal is low. The levels and the
// models: https://platform.claude.com/docs/en/build-with-claude/effort
func ClaudeEffort(req *ChatCompletionRequest) string {
	if req == nil || req.SettingsAsBefore&AddsEffort != 0 {
		return ""
	}
	var asked string
	if json.Unmarshal(req.Extra["reasoning_effort"], &asked) != nil {
		return ""
	}
	family, version := claudeVersion(req.Model)
	var has, xhigh, highest bool
	switch family {
	case "opus":
		has, highest, xhigh = version >= 405, version >= 406, version >= 407
	case "sonnet":
		has, highest, xhigh = version >= 406, version >= 406, version >= 500
	case "haiku":
		has, highest, xhigh = version >= 505, version >= 505, version >= 505
	case "fable", "mythos":
		has, highest, xhigh = true, true, version >= 500
	}
	switch level := strings.ToLower(strings.TrimSpace(asked)); level {
	case "low", "medium", "high":
		if has {
			return level
		}
	case "minimal":
		if has {
			return "low"
		}
	case "xhigh":
		if xhigh {
			return level
		}
	case "max":
		if highest {
			return level
		}
	}
	return ""
}

// BedrockClaudeEffort is ClaudeEffort on Bedrock, where Opus 4.5 takes an effort
// behind a beta flag only:
// https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-anthropic-claude-messages-request-response.html
// Converse has the schema of an answer in a field of its own and the effort
// among the model's fields. AWS does not say that the two go together, so a
// request with a schema keeps the schema.
func BedrockClaudeEffort(req *ChatCompletionRequest) string {
	if req == nil {
		return ""
	}
	if family, version := claudeVersion(req.Model); family == "opus" && version == 405 {
		return ""
	}
	if req.ResponseFormat != nil && req.ResponseFormat.Type == "json_schema" && BedrockConverse(req.Model) {
		return ""
	}
	return ClaudeEffort(req)
}

// AsksClaude reports whether req asks a Claude for an effort that it has, wherever it is
// served, and whether that is more than what the model does by itself. OpenRouter switches
// the thinking of a Claude before Claude 5 on when it gets an effort, and leaves it off
// otherwise: https://openrouter.ai/api/v1/models (reasoning.default_enabled)
func AsksClaude(req *ChatCompletionRequest, atRouter bool) (asks, longer bool) {
	if ClaudeEffort(req) == "" {
		return false, false
	}
	family, version := claudeVersion(req.Model)
	asleep := atRouter && version < 500 && family != "fable" && family != "mythos"
	return true, asleep || claudeWorksLonger(req)
}

// ownHigh is the last version of each family that works at high by itself. Opus 5.5 and
// 5.6, Sonnet 5.6 and Haiku 5.5 work at medium (the page above, "Default effort level").
var ownHigh = map[string]int{"opus": 500, "sonnet": 505, "fable": 502, "mythos": 502}

// claudeWorksLonger reports whether req asks for more effort than the model's own level.
// With less, or the same, an answer does not take longer than without any. A model that is
// newer than these lists counts as one that works at medium: high can be more for it.
func claudeWorksLonger(req *ChatCompletionRequest) bool {
	own := "medium"
	if family, version := claudeVersion(req.Model); version > 0 && version <= ownHigh[family] {
		own = "high"
	}
	levels := []string{"low", "medium", "high", "xhigh", "max"}
	return slices.Index(levels, ClaudeEffort(req)) > slices.Index(levels, own)
}
