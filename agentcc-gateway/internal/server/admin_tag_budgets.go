package server

import (
	"cmp"
	"encoding/json"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
)

// tagBudgetSpend is what one tag budget counted in its current period: every
// request that carries the tag, also those the budget is not held to yet.
type tagBudgetSpend struct {
	Period string `json:"period"`
	// SpentUSD is null while the gateway does not know the spend: right after
	// a start, and when it cannot read the shared ledger.
	SpentUSD *float64 `json:"spent_usd"`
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
				if s.budgetLevelSpend != nil {
					if usd, known := s.budgetLevelSpend(orgID, budgetplugin.LevelRequestTag, key, one.Period); known {
						usd = models.SpendUSD(usd)
						one.SpentUSD = &usd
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
