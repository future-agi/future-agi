package server

import (
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// The budget of a first call that is refused holds for the next calls of its run,
// however the call sends the budget and picks its provider. A higher budget
// replaces it.
func TestARefusedFirstCallSetsTheBudgetOfItsRun(t *testing.T) {
	up := startHookUpstream(t, 0)
	prefix := fmt.Sprintf("test:first-call:%d:", time.Now().UnixNano())
	ht := r7BudgetGateway(t, up.URL, redisstate.NewAgentBudgetStore(r7AgentRedis(t, prefix), prefix))
	small, enough := r7USD(r7Worst(t, ht, 100)), r7USD(3*r7Worst(t, ht, 2000))
	for _, tc := range []struct {
		name     string
		inBody   bool
		provider []string
	}{
		{name: "headers"},
		{name: "metadata.agent", inBody: true},
		{name: "a pinned provider", provider: []string{"x-agentcc-provider-lock", "openai"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			run := strings.ReplaceAll(tc.name, " ", "-")
			send := func(budget string) (int, string) {
				t.Helper()
				body, headers := r7BudgetBody, append([]string{"x-agentcc-run-id", run}, tc.provider...)
				if budget != "" && tc.inBody {
					body = strings.Replace(body, "{", fmt.Sprintf(`{"metadata":{"agent":{"run_id":%q,"budget_usd":%s}},`, run, budget), 1)
				} else if budget != "" {
					headers = append(headers, "x-agentcc-budget-usd", budget)
				}
				w := r7BudgetChat(t, ht, r7BudgetKey, body, headers...)
				if w.Code == http.StatusOK {
					return w.Code, w.Header().Get(agentbudget.HeaderBudgetRemaining)
				}
				code, _ := r7ErrorMeta(t, w.Body.Bytes())
				return w.Code, code
			}
			for _, budget := range []string{small, ""} {
				if status, code := send(budget); status != http.StatusPaymentRequired || code != agentbudget.CodeBudgetExhausted {
					t.Fatalf("budget %q: HTTP %d %s, want 402 %s", budget, status, code, agentbudget.CodeBudgetExhausted)
				}
			}
			for _, budget := range []string{enough, ""} {
				if status, left := send(budget); status != http.StatusOK || left == "" {
					t.Fatalf("budget %q: HTTP %d, remaining %q, want it served in the higher budget", budget, status, left)
				}
			}
		})
	}
}
