package budget

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestErrorCategoryInBudgetLogBatch(t *testing.T) {
	p, _ := r7Plugin(t, &tenant.BudgetsConfig{Enabled: true, OrgLimit: 0.000001, HardLimit: true})
	r7Spend(t, p, "1.00", nil)
	rp := newRFLogerrPipeline(t, p)

	const requestID = "req_budget_error_category"
	err := rp.send(t, requestID, r7Now, nil)
	entries := rp.sent(t)
	if err == nil {
		t.Fatal("the org budget admitted a request past its limit")
	}
	if len(entries) != 1 {
		t.Fatalf("the log webhook got %d entries, want 1", len(entries))
	}
	entry := entries[0]
	if entry["request_id"] != requestID || entry["status_code"] != float64(http.StatusTooManyRequests) || entry["error_code"] != "org_budget_exceeded" {
		t.Fatalf("got request_id=%v status_code=%v error_code=%v, want %s 429 org_budget_exceeded",
			entry["request_id"], entry["status_code"], entry["error_code"], requestID)
	}
	if got := entry["error_category"]; got != "budget" {
		t.Errorf("budget log batch error_category = %v, want budget", got)
	}
}
