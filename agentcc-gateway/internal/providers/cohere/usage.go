package cohere

import (
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// UnmarshalJSON reads each count by itself, also one with decimals (10.0): Cohere
// describes them as doubles. A usage in another form reports nothing, and does not cost
// the answer that it comes with, or the mark of a stream's end.
func (u *cohereUsage) UnmarshalJSON(data []byte) error {
	var parts struct {
		BilledUnits  json.RawMessage `json:"billed_units"`
		Tokens       json.RawMessage `json:"tokens"`
		CachedTokens json.RawMessage `json:"cached_tokens"`
	}
	_ = json.Unmarshal(data, &parts)
	type counts struct {
		InputTokens  models.ReportedCount `json:"input_tokens"`
		OutputTokens models.ReportedCount `json:"output_tokens"`
		SearchUnits  models.ReportedCount `json:"search_units"`
	}
	var billed, tokens *counts
	if json.Unmarshal(parts.BilledUnits, &billed) == nil && billed != nil {
		u.BilledUnits = &cohereBilledUnits{InputTokens: billed.InputTokens.Pointer(), OutputTokens: billed.OutputTokens.Pointer(), SearchUnits: billed.SearchUnits.Int()}
	}
	if json.Unmarshal(parts.Tokens, &tokens) == nil && tokens != nil {
		u.Tokens = &cohereTokens{InputTokens: tokens.InputTokens.Pointer(), OutputTokens: tokens.OutputTokens.Pointer()}
	}
	if json.Unmarshal(parts.CachedTokens, &u.CachedTokens) != nil {
		var cached models.ReportedCount // "200"
		_ = json.Unmarshal(parts.CachedTokens, &cached)
		u.CachedTokens = float64(cached.Int())
	}
	return nil
}

// toUsage counts the units that Cohere bills. Beside them Cohere tells all tokens of the
// call, with those that it adds itself and charges nobody for. A call never counts more
// than these, and it counts them where Cohere tells no billed units.
func (u *cohereUsage) toUsage() *models.Usage {
	var tokens cohereTokens
	if u.Tokens != nil {
		tokens = *u.Tokens
	}
	if u.BilledUnits != nil {
		tokens.InputTokens = lowerCount(u.BilledUnits.InputTokens, tokens.InputTokens)
		tokens.OutputTokens = lowerCount(u.BilledUnits.OutputTokens, tokens.OutputTokens)
	}
	usage := models.NewUsage(tokens.InputTokens, tokens.OutputTokens)
	// A part of the input that is counted: Cohere can tell more cached tokens than it bills input.
	usage.PromptDetails.CachedTokens = min(max(0, int(u.CachedTokens)), usage.PromptTokens)
	usage.MergeDetails()
	return usage
}

// lowerCount is the lower of two counts. One that is missing or below 0 is no count.
func lowerCount(a, b *int) *int {
	switch {
	case a == nil || *a < 0:
		return b
	case b == nil || *b < 0:
		return a
	}
	return new(min(*a, *b))
}
