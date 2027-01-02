package server

import (
	"encoding/json"
	"net/http"

	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
)

// SetBudgetSeedHold makes /readyz and /-/health report the start-up spend
// seed's hold on the blocking budgets: hold reports whether it holds and the
// reason class of the seed's last failure (budget.Plugin.SpendSeedHold).
// Call before serving.
func (s *Server) SetBudgetSeedHold(hold func() (held bool, reason string)) {
	s.budgetSeedHold = hold
}

// SetSpendReseed installs the operator's re-seed (POST
// /-/admin/budgets/reseed): reseed runs the start-up spend seed now when it
// holds the blocking budgets and reports whether it did (false: nothing
// held). Call before serving.
func (s *Server) SetSpendReseed(reseed func() bool) {
	s.spendReseed = reseed
}

// budgetHoldSummary is "budgets held: spend seed failing: <reason>" (or
// "... pending" before the first failure) while the seed holds the blocking
// budgets, else "".
func (s *Server) budgetHoldSummary() string {
	if s.budgetSeedHold == nil {
		return ""
	}
	return budgetplugin.HoldSummary(s.budgetSeedHold())
}

// addBudgetHold puts the start-up spend seed's hold into a ready /readyz
// body: "budgets_held" (true or false) on a gateway that seeds budget
// spend, and "budgets", the hold's one line, while it holds. The hold never
// makes the replica unready, whatever else the body reports: every blocking
// budget already fails closed on its own (503 budget_state_unavailable),
// calls held to no blocking budget still serve, and every replica of one
// control plane holds at once, so a 503 here would take them all out of
// service together.
func (s *Server) addBudgetHold(body map[string]any) {
	if s.budgetSeedHold == nil {
		return
	}
	hold := s.budgetHoldSummary()
	body["budgets_held"] = hold != ""
	if hold != "" {
		body["budgets"] = hold
	}
}

// adminBudgetReseed answers POST /-/admin/budgets/reseed under the admin
// token: 202 reseed_started when the seed held the budgets and now runs at
// once, 200 not_held when nothing is held, 404 on a gateway that does not
// seed budget spend (no control plane, or no budget plugin). The seed still
// lifts the hold only once it has read the summary: a re-seed that fails
// again keeps the budgets held (fail closed) and logs why.
func (s *Server) adminBudgetReseed(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	w.Header().Set("Content-Type", "application/json")
	if s.spendReseed == nil {
		w.WriteHeader(http.StatusNotFound)
		json.NewEncoder(w).Encode(map[string]string{"status": "error", "error": "this gateway does not seed budget spend"})
		return
	}
	if !s.spendReseed() {
		w.WriteHeader(http.StatusOK)
		json.NewEncoder(w).Encode(map[string]string{"status": "not_held", "detail": "the spend seed has succeeded; no budget is held"})
		return
	}
	w.WriteHeader(http.StatusAccepted)
	json.NewEncoder(w).Encode(map[string]string{"status": "reseed_started", "detail": "the spend seed runs now; GET /readyz shows the hold until it succeeds"})
}
