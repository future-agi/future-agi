package modeldb

import (
	"slices"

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

// EffortFor is the level that the model is asked for when a client that knows another
// model's levels wants level: that one, or the next lower one that the model has. A model
// without minimal is asked for low, its least. "" says that nothing fits, or that the model
// does not reason. Where the table does not say which levels a model takes, it is asked for
// the three that every one of them has.
func (m *ModelInfo) EffortFor(level string) string {
	if m == nil || !m.Capabilities.Reasoning {
		return ""
	}
	has := m.Efforts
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

// WorksLonger reports whether the model can need more time with level than with what it does
// by itself. It can where the table does not say what that is: some do not reason then.
func (m *ModelInfo) WorksLonger(level string) bool {
	return m == nil || m.OwnEffort == "" || slices.Index(models.EffortLevels, level) > slices.Index(models.EffortLevels, m.OwnEffort) // none is before all of them
}
