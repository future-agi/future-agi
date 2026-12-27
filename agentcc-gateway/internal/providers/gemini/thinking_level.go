package gemini

import (
	"slices"
	"strings"
)

// A caller's reasoning_effort goes to Gemini as thinkingLevel. Google answers 400 to a
// level that the model does not have, so the model gets the nearest one that it has.
//
//   - https://ai.google.dev/gemini-api/docs/thinking?generate-content=true (levels and
//     budgets of each model)
//   - https://ai.google.dev/gemini-api/docs/openai (a reasoning_effort as a budget)
//
// A model that is not named here gets the caller's word: it can be newer than the list.
var thinkingLevels = []struct {
	family string // a name, and its previews and dated versions
	levels []string
}{
	{"gemini-4-carbon", []string{"low", "medium", "high"}},
	{"gemini-4-argon", []string{"low", "medium", "high"}},
	{"gemini-4-neon", []string{"low", "medium", "high", "xhigh"}},
	{"gemini-4-hydrogen", []string{"low", "medium", "high", "xhigh"}},
	{"gemini-helium", []string{"minimal", "low", "medium", "high", "xhigh"}},
	{"gemini-3.8-flash", []string{"low", "medium", "high"}},
	{"gemini-3.6-flash", []string{"minimal", "low", "medium", "high"}},
	{"gemini-3.5-flash-lite", []string{"minimal", "low", "medium", "high"}},
	{"gemini-3.1-pro", []string{"low", "medium", "high"}},
	{"gemini-3.1-flash-lite", []string{"minimal", "low", "medium", "high"}},
	{"gemini-3-flash", []string{"minimal", "low", "medium", "high"}},
	{"gemini-3-pro", []string{"low", "high"}},
}

// allLevels are the words of reasoning_effort, from less to more. Thinking cannot be
// turned off from Gemini 3 on, so none is the least that a model has.
var allLevels = []string{"none", "minimal", "low", "medium", "high", "xhigh", "max"}

// budgets of the 2.5 models, which know no level.
var levelBudgets = map[string]int{"none": 0, "minimal": 1024, "low": 1024, "medium": 8192, "high": 24576, "xhigh": 24576, "max": 24576}

// fitThinking changes a level that model would refuse. vertexAI tells the two servers of
// Gemini 2.5 apart: on the Gemini API only 2.5 Flash-Lite is left, and Google answers the
// others with Gemini 3, which has levels.
func fitThinking(gr *geminiRequest, model string, vertexAI bool) {
	if gr.GenerationConfig == nil || gr.GenerationConfig.ThinkingConfig == nil {
		return
	}
	tc := gr.GenerationConfig.ThinkingConfig
	asked := slices.Index(allLevels, tc.ThinkingLevel)
	if asked < 0 {
		return // a budget, or a word that only Google can know
	}
	if hasFamily(model, "gemini-2.5-flash-lite") || vertexAI && (hasFamily(model, "gemini-2.5-flash") || hasFamily(model, "gemini-2.5-pro")) {
		budget := levelBudgets[tc.ThinkingLevel]
		if budget == 0 && hasFamily(model, "gemini-2.5-pro") {
			budget = 128 // its least
		}
		// Thoughts cannot be asked for when there are none.
		*tc = geminiThinkingConfig{IncludeThoughts: budget > 0, ThinkingBudget: &budget}
		return
	}
	for _, known := range thinkingLevels {
		if !hasFamily(model, known.family) {
			continue
		}
		fit := known.levels[0]
		for _, level := range known.levels {
			if slices.Index(allLevels, level) <= asked {
				fit = level
			}
		}
		tc.ThinkingLevel = fit
		return
	}
}

// hasFamily is false for a variant that is a model of its own, such as
// gemini-3.1-flash-lite-image.
func hasFamily(model, family string) bool {
	version, ok := strings.CutPrefix(model, family)
	return ok && (version == "" || strings.HasPrefix(version, "-preview") || strings.HasPrefix(version, "-latest") ||
		len(version) > 1 && version[0] == '-' && version[1] >= '0' && version[1] <= '9')
}
