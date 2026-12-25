package openai

import (
	"strconv"
	"strings"
)

// toolRoute says on which of OpenAI's endpoints a model takes function tools. The
// Responses API takes them for every model.
type toolRoute int

const (
	// toolsOnChat: chat completions take them.
	toolsOnChat toolRoute = iota
	// toolsWithoutEffort: chat completions refuse them beside a reasoning effort
	// other than "none".
	toolsWithoutEffort
	// toolsOnlyWithNone: chat completions take them only beside the reasoning
	// effort "none", so they refuse a request that names no effort.
	toolsOnlyWithNone
	// toolsOnResponses: chat completions never take them.
	toolsOnResponses
)

// toolRoutes is the one table of these rules, from OpenAI's own pages (read on 25
// December 2026):
//
//   - guides/migrate-to-responses: from GPT-5.4 on, chat completions take no tools
//     beside an effort other than "none";
//   - guides/latest-model (GPT-6 Astra): GPT-6 Astra, GPT-6.1 Sol and GPT-6.1 Terra
//     take tools on the Responses API only, GPT-6 Sol and GPT-6 Luna on chat
//     completions only with "none";
//   - guides/deployment-checklist: "GPT-6.3 Astra, GPT-6.2 Astra, GPT-6.2 Sol, and
//     GPT-6.1 Terra require Responses for tool calling";
//   - the pages of GPT-5.4 Pro and GPT-5.5 Pro: chat completions do not serve them.
//
// A family is a name and every name that goes on after it with "-": a date, a size,
// "-pro".
var toolRoutes = []struct {
	family string
	route  toolRoute
}{
	{"gpt-5.4-pro", toolsOnResponses}, // before its family: the first match counts
	{"gpt-5.5-pro", toolsOnResponses},
	{"gpt-5.4", toolsWithoutEffort},
	{"gpt-5.5", toolsWithoutEffort},
	{"gpt-5.6", toolsOnlyWithNone},
	{"gpt-6-sol", toolsOnlyWithNone},
	{"gpt-6-luna", toolsOnlyWithNone},
	{"gpt-6-astra", toolsOnResponses},
	{"gpt-6.1-sol", toolsOnResponses},
	{"gpt-6.1-terra", toolsOnResponses},
	{"gpt-6.2-sol", toolsOnResponses},
	{"gpt-6.2-astra", toolsOnResponses},
	{"gpt-6.3-astra", toolsOnResponses},
	{"gpt-35-turbo", toolsOnChat}, // GPT-3.5 Turbo, as Azure writes it
}

// firstResponsesMajor is the first GPT version whose names go to the Responses API
// with their tools when toolRoutes does not have them: OpenAI's guides send tools
// there since GPT-6.
const firstResponsesMajor = 6

// toolRouteOf returns the rule for model, with or without a provider's prefix
// ("openai/gpt-6-sol").
func toolRouteOf(model string) toolRoute {
	model = strings.ToLower(model[strings.LastIndexByte(model, '/')+1:])
	for _, r := range toolRoutes {
		if model == r.family || strings.HasPrefix(model, r.family+"-") {
			return r.route
		}
	}
	version, ok := strings.CutPrefix(model, "gpt-")
	if !ok {
		return toolsOnChat
	}
	digits := version
	if end := strings.IndexAny(version, ".-"); end >= 0 {
		digits = version[:end]
	}
	if major, err := strconv.Atoi(digits); err == nil && major >= firstResponsesMajor {
		return toolsOnResponses
	}
	return toolsOnChat
}
