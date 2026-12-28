package openai

import (
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ToolRoute says on which of the two chat endpoints a model takes the caller's tools,
// functions and custom tools: OpenAI's guides say "tool calling" for both.
// The Responses API takes them for every model. The rules are in the order of what
// they refuse on chat completions, the strictest last.
type ToolRoute int

const (
	// ToolsOnChat: chat completions take them.
	ToolsOnChat ToolRoute = iota
	// ToolsWithoutEffort: chat completions refuse them beside a reasoning effort
	// other than "none".
	ToolsWithoutEffort
	// ToolsOnlyWithNone: chat completions take them only beside the reasoning
	// effort "none", so they refuse a request that names no effort.
	ToolsOnlyWithNone
	// ToolsOnResponses: chat completions never take them.
	ToolsOnResponses
	// NotOnChat: chat completions do not serve the model, so they refuse every
	// request, with tools or without.
	NotOnChat
)

// Refuses reports whether chat completions refuse req under the rule r: it carries
// tools of the caller, and the reasoning effort it names or leaves out is not one that
// r allows beside them. A request whose tools are all of another type is left on chat
// completions for the upstream to answer. Under NotOnChat they refuse every request.
func (r ToolRoute) Refuses(req *models.ChatCompletionRequest) bool {
	if r == NotOnChat {
		return true
	}
	if !HasOwnTool(req) {
		return false
	}
	switch effort := reasoningEffort(req); r {
	case ToolsOnResponses:
		return true
	case ToolsOnlyWithNone:
		return effort != effortNone
	case ToolsWithoutEffort:
		return effort != "" && effort != effortNone
	default:
		return false
	}
}

// ToolRouteRefusing is the mildest rule that refuses req, for a host that did.
func ToolRouteRefusing(req *models.ChatCompletionRequest) ToolRoute {
	switch reasoningEffort(req) {
	case effortNone:
		return ToolsOnResponses
	case "":
		return ToolsOnlyWithNone
	default:
		return ToolsWithoutEffort
	}
}

// toolRoutes is the one table of these rules, from the vendors' own pages (read on
// 25 December 2026). OpenAI:
//
//   - guides/migrate-to-responses: from GPT-5.4 on, chat completions take no tools
//     beside an effort other than "none";
//   - guides/latest-model (GPT-6 Astra): GPT-6 Astra, GPT-6.1 Sol and GPT-6.1 Terra
//     take tools on the Responses API only, GPT-6 Sol and GPT-6 Luna on chat
//     completions only with "none";
//   - guides/deployment-checklist: "GPT-6.3 Astra, GPT-6.2 Astra, GPT-6.2 Sol, and
//     GPT-6.1 Terra require Responses for tool calling";
//   - the pages of GPT-5 pro, GPT-5.2 Pro, GPT-5.4 Pro, GPT-5.5 Pro and
//     GPT-5.3-Codex: chat completions do not serve them.
//
// Azure OpenAI, "Tool calling with reasoning models": the same but for GPT-5.6, which
// takes tools there when no effort is sent, and GPT-6.1 Terra, which takes them with
// "none". It names no rule for GPT-5.4 and GPT-5.5. Its table "API and feature
// support" has GPT-5 pro, GPT-5.4 Pro, o3-pro, codex-mini and every Codex of GPT-5 on
// the Responses API only.
//
// A family is a name and every name that goes on after it with "-": a date, a size,
// "-pro".
var toolRoutes = []struct {
	family        string
	openAI, azure ToolRoute
}{
	{"gpt-5-pro", NotOnChat, NotOnChat}, // calendar:allow Azure serves it on
	{"gpt-5.2-pro", NotOnChat, NotOnChat},
	{"gpt-5.4-pro", NotOnChat, NotOnChat}, // before its family: the first match counts
	{"gpt-5.5-pro", NotOnChat, NotOnChat},
	{"gpt-5.3-codex", NotOnChat, NotOnChat},
	{"gpt-5-codex", ToolsOnChat, NotOnChat}, // OpenAI ended these; Azure serves them on
	{"gpt-5.1-codex", ToolsOnChat, NotOnChat},
	{"gpt-5.2-codex", ToolsOnChat, NotOnChat},
	{"codex-mini", ToolsOnChat, NotOnChat},
	{"o3-pro", ToolsOnChat, NotOnChat}, // calendar:allow Azure serves it on
	{"gpt-5.4", ToolsWithoutEffort, ToolsOnChat},
	{"gpt-5.5", ToolsWithoutEffort, ToolsOnChat},
	{"gpt-5.6", ToolsOnlyWithNone, ToolsWithoutEffort},
	{"gpt-6-sol", ToolsOnlyWithNone, ToolsOnlyWithNone},
	{"gpt-6-luna", ToolsOnlyWithNone, ToolsOnlyWithNone},
	{"gpt-6-astra", ToolsOnResponses, ToolsOnResponses},
	{"gpt-6.1-sol", ToolsOnResponses, ToolsOnResponses},
	{"gpt-6.1-terra", ToolsOnResponses, ToolsOnlyWithNone},
	{"gpt-6.2-sol", ToolsOnResponses, ToolsOnResponses},
	{"gpt-6.2-astra", ToolsOnResponses, ToolsOnResponses},
	{"gpt-6.3-astra", ToolsOnResponses, ToolsOnResponses},
	{"gpt-35-turbo", ToolsOnChat, ToolsOnChat}, // GPT-3.5 Turbo, as Azure writes it
}

// firstResponsesMajor is the first GPT version whose names go to the Responses API
// with their tools when toolRoutes does not have them: OpenAI's guides send tools
// there since GPT-6.
const firstResponsesMajor = 6

// AzureToolRoute is the rule for an Azure deployment that has a model's name. A
// deployment has the name that its owner gave it, so a name that is not in the table
// says nothing.
func AzureToolRoute(deployment string) ToolRoute {
	_, azure, _ := toolRoutesOf(deployment)
	return azure
}

// toolRouteOf returns OpenAI's rule for model.
func toolRouteOf(model string) ToolRoute {
	if route, _, ok := toolRoutesOf(model); ok {
		return route
	}
	version, ok := strings.CutPrefix(bareModel(model), "gpt-")
	if !ok {
		return ToolsOnChat
	}
	digits := version
	if end := strings.IndexAny(version, ".-"); end >= 0 {
		digits = version[:end]
	}
	if major, err := strconv.Atoi(digits); err == nil && major >= firstResponsesMajor {
		return ToolsOnResponses
	}
	return ToolsOnChat
}

// toolRoutesOf looks model up in the table.
func toolRoutesOf(model string) (openAI, azure ToolRoute, ok bool) {
	model = bareModel(model)
	for _, r := range toolRoutes {
		if model == r.family || strings.HasPrefix(model, r.family+"-") {
			return r.openAI, r.azure, true
		}
	}
	return ToolsOnChat, ToolsOnChat, false
}

// bareModel is model without a provider's prefix ("openai/gpt-6-sol").
func bareModel(model string) string {
	return strings.ToLower(model[strings.LastIndexByte(model, '/')+1:])
}
