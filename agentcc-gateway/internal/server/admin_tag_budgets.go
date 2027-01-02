package server

import (
	"cmp"
	"encoding/json"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// orgBudgetSpend is what the organization budget counted in its current period.
type orgBudgetSpend struct {
	Period   string   `json:"period"`
	SpentUSD *float64 `json:"spent_usd"`
}

// tagBudgetSpend is what one tag budget counted in its current period: every
// request that carries the tag, also those the budget is not held to yet.
type tagBudgetSpend struct {
	Period string `json:"period"`
	// SpentUSD is null while the gateway does not know the spend: right after
	// a start, when it cannot read the shared ledger, and without one when the
	// gateway started inside the period.
	SpentUSD *float64 `json:"spent_usd"`
	// CountsSince is from when a gateway without a shared ledger counts.
	CountsSince *time.Time `json:"counts_since,omitempty"`
}

// SetTagBudgetSpend wires what a tag budget has spent (budget.Plugin.TagSpend).
func (s *Server) SetTagBudgetSpend(spend func(orgID, key, period string) (usd float64, known bool, since time.Time)) {
	s.tagBudgetSpend = spend
}

// adminOrgTagBudgets serves GET /-/orgs/{org_id}/budgets/tags: the spend of each
// tag budget of one org, by its key, along with the organization budget's live
// spend in its configured period. Request logs cannot answer either in full:
// logs are not always stored, and unpriced calls under blocking budgets are
// counted conservatively only by the gateway.
func (s *Server) adminOrgTagBudgets(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	orgID := r.URL.Query().Get("org_id") // Bound from the route by Router.
	if orgID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_org_id", "org_id is required"))
		return
	}
	tags := map[string]tagBudgetSpend{}
	var orgSpend *orgBudgetSpend
	if s.TenantStore != nil {
		if org := s.TenantStore.Get(orgID); org != nil && org.Budgets != nil {
			orgPeriod := cmp.Or(org.Budgets.OrgPeriod, org.Budgets.DefaultPeriod, "monthly")
			if s.budgetLevelSpend != nil {
				if usd, known := s.budgetLevelSpend(orgID, "org", "", orgPeriod); known {
					usd = models.SpendUSD(usd)
					orgSpend = &orgBudgetSpend{Period: orgPeriod, SpentUSD: &usd}
				}
			}
			for key, level := range org.Budgets.Tags {
				if level == nil {
					continue
				}
				one := tagBudgetSpend{Period: cmp.Or(level.Period, org.Budgets.DefaultPeriod, "monthly")}
				if s.tagBudgetSpend != nil {
					usd, known, since := s.tagBudgetSpend(orgID, key, one.Period)
					if known {
						usd = models.SpendUSD(usd)
						one.SpentUSD = &usd
					} else if !since.IsZero() {
						since = since.Truncate(time.Second)
						one.CountsSince = &since
					}
				}
				tags[key] = one
			}
		}
	}
	answer := map[string]any{"org_id": orgID, "tags": tags}
	if orgSpend != nil {
		answer["org"] = orgSpend
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	_ = json.NewEncoder(w).Encode(answer)
}
