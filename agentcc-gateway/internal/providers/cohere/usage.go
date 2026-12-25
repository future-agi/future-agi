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
		BilledUnits json.RawMessage `json:"billed_units"`
		Tokens      json.RawMessage `json:"tokens"`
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
	return nil
}

func (u *cohereUsage) toUsage() *models.Usage {
	var tokens cohereTokens
	if u.Tokens != nil {
		tokens = *u.Tokens
	}
	if u.BilledUnits != nil {
		tokens.InputTokens = lowerCount(u.BilledUnits.InputTokens, tokens.InputTokens)
		tokens.OutputTokens = lowerCount(u.BilledUnits.OutputTokens, tokens.OutputTokens)
	}
	return models.NewUsage(tokens.InputTokens, tokens.OutputTokens)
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
