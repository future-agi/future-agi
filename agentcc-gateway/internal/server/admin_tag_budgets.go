package server

import (
	"cmp"
	"encoding/json"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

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
// tag budget of one org, by its key. Request logs cannot answer it: they are not
// always stored, and the gateway holds the budget to its own count.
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
	if s.TenantStore != nil {
		if org := s.TenantStore.Get(orgID); org != nil && org.Budgets != nil {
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
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	_ = json.NewEncoder(w).Encode(map[string]any{"org_id": orgID, "tags": tags})
}
