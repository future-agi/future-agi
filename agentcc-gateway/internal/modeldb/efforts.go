package modeldb

import (
	"cmp"
	"regexp"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// statedEfforts is what an entry of the price table says of the levels of reasoning that
// its model takes: a list, or one mark for each level that not every model has.
type statedEfforts struct {
	List    []string `json:"reasoning_effort_levels"`
	Default string   `json:"default_reasoning_effort"`
	Minimal *bool    `json:"supports_minimal_reasoning_effort"`
	Low     *bool    `json:"supports_low_reasoning_effort"`
	XHigh   *bool    `json:"supports_xhigh_reasoning_effort"`
	Max     *bool    `json:"supports_max_reasoning_effort"`
}

// efforts is nil when the entry says nothing of them.
func (s statedEfforts) efforts() []string {
	if len(s.List) > 0 {
		return s.List
	}
	if s.Minimal == nil && s.Low == nil && s.XHigh == nil && s.Max == nil {
		return nil
	}
	levels := []string{"medium", "high"}
	for level, has := range map[string]bool{"minimal": stated(s.Minimal), "low": s.Low == nil || *s.Low, "xhigh": stated(s.XHigh), "max": stated(s.Max)} {
		if has {
			levels = append(levels, level)
		}
	}
	return levels
}

// vendorsEfforts is what the vendors' pages say where the table is silent or wrong: at which
// level models work by themselves, and which levels GPT-6 takes, whose newest models the
// table does not have at first, and Mistral Large 4. A family is a name
// and every name that goes on after it with "-", but for the variants that are models of
// their own (otherModels).
//
//   - https://developers.openai.com/api/docs/models (the page of each model)
//   - https://learn.microsoft.com/en-us/azure/ai-foundry/openai/how-to/reasoning
//   - https://api-docs.deepseek.com/guides/thinking_mode
//   - https://docs.mistral.ai/capabilities/reasoning
//   - https://openrouter.ai/api/v1/models (default_effort: GPT-6.2, GPT-6.3, gpt-oss)
var vendorsEfforts = []struct {
	family, own string
	levels      []string
}{
	{"gpt-5.1", "none", nil}, {"gpt-5.2", "none", nil}, {"gpt-5.4", "none", nil},
	{"gpt-5", "medium", nil}, // calendar:allow callers use it until its last day
	{"gpt-5.5", "medium", nil}, {"gpt-5.6", "medium", nil},
	{"gpt-6", "medium", fromLow}, {"gpt-6.1", "medium", fromLow}, {"gpt-6.2", "medium", fromLow}, {"gpt-6.3", "medium", fromLow},
	{"gpt-oss", "medium", nil}, {"o1", "medium", nil}, {"o3", "medium", nil}, {"o4-mini", "medium", nil}, // calendar:allow callers use them until their last day
	{"deepseek-v4", "high", nil}, {"deepseek-flash", "high", nil},
	{"mistral-large-4", "high", []string{"low", "medium", "high"}},
}

var (
	fromLow     = []string{"low", "medium", "high", "xhigh", "max"}
	otherModels = regexp.MustCompile(`^(gpt|o\d).*-(pro|codex|chat|cyber|deep-research|preview)\b`)
)

// vendorsWord is the entry of vendorsEfforts for a model's name, with a provider before it
// or not.
func vendorsWord(model string) (own string, levels []string) {
	model = strings.ToLower(model[strings.LastIndexByte(model, '/')+1:])
	if otherModels.MatchString(model) {
		return "", nil
	}
	for _, known := range vendorsEfforts {
		if model == known.family || strings.HasPrefix(model, known.family+"-") {
			return known.own, known.levels
		}
	}
	return "", nil
}

// EffortFor is the level that a model, of which info can be nil, is asked for when a client
// that knows another model's levels wants level: that one, or the next lower one that the
// model has. A model without minimal is asked for low, its least. "" says that nothing fits,
// or that the model does not reason, or that nobody knows it. Where nobody says which levels
// a model that reasons takes, it is asked for the three that every one of them has.
func EffortFor(info *ModelInfo, model, level string) string {
	_, has := vendorsWord(model)
	if info != nil && !info.Capabilities.Reasoning || info == nil && has == nil {
		return ""
	}
	if has == nil && info != nil {
		has = info.Efforts
	}
	if has == nil {
		has = []string{"low", "medium", "high"}
	}
	for at := slices.Index(models.EffortLevels, level); at >= 0; at-- {
		if slices.Contains(has, models.EffortLevels[at]) {
			return models.EffortLevels[at]
		}
	}
	if level == "minimal" && slices.Contains(has, "low") {
		return "low"
	}
	return ""
}

// WorksLonger reports whether a model, of which info can be nil, can do more with level than
// what it does by itself. It can where nobody says what that is: some do not reason then.
func WorksLonger(info *ModelInfo, model, level string) bool {
	own, _ := vendorsWord(model)
	if info != nil {
		own = cmp.Or(info.OwnEffort, own)
	}
	return own == "" || slices.Index(models.EffortLevels, level) > slices.Index(models.EffortLevels, own) // none is before all of them
}
