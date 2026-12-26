package cohere

import "github.com/futureagi/agentcc-gateway/internal/models"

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
