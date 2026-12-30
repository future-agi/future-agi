package server

import (
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// SetBudgetLevelSpend lets GET /v1/key say what the key's budget has spent:
// spend is what one budget level of an organization counted in its current
// period, and whether that is known (budget.Plugin.LevelSpend). Call before
// serving.
func (s *Server) SetBudgetLevelSpend(spend func(orgID, level, key, period string) (usd float64, known bool)) {
	s.budgetLevelSpend = spend
}

// SetBudgetLevelModelSpend lets limits report spend for one model without
// substituting the key's cumulative spend.
func (s *Server) SetBudgetLevelModelSpend(spend func(orgID, level, key, period, model string) (usd float64, known bool)) {
	s.budgetLevelModelSpend = spend
}

// keyBudgetSpend is the spend and the rest of key's budget, stored under
// budgetKey, or nil for both when the gateway does not know the spend. It
// counts a key's calls under the key's ID and name; a budget stored under the
// key prefix counts nothing. The rest is never below zero: the last call may
// take the spend past the limit.
func (s *Server) keyBudgetSpend(orgID string, key *auth.APIKey, budgetKey, period string, limit float64) (spent, remaining *float64) {
	if s.budgetLevelSpend == nil || (budgetKey != key.ID && budgetKey != key.Name) {
		return nil, nil
	}
	usd, known := s.budgetLevelSpend(orgID, "key", budgetKey, period)
	if !known {
		return nil, nil
	}
	usd = models.SpendUSD(usd)
	left := models.SpendUSD(max(limit-usd, 0))
	return &usd, &left
}
