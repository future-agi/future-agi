package main

import (
	"net/http"
	"strings"
	"testing"
	"time"
)

// An org's own budgets apply whether or not the global budgets are enabled.
// The gateway runs as built (its main, in a child process) with budgets left
// out of its config file, so the global levels are off, and loads org-local's
// settings from a fake control plane: a hard org limit of one micro-dollar.
// A request is admitted and its spend counted, after which the org's requests
// are refused.
func TestOrgBudgetAppliesWithGlobalBudgetsDisabled(t *testing.T) {
	const orgs = `{"org-local":{"budgets":` +
		`{"enabled":true,"org_limit":0.000001,"hard_limit":true}}}`
	g := startOrgIPACLGateway(t, "", orgs, false)

	// The org settings land in the store just after they are served, and the
	// first admitted request has to be counted before the limit is reached.
	admitted := false
	code, body := 0, ""
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(50 * time.Millisecond) {
		code, body = orgChat(g.url, "sk-org-local-0001")
		if code == http.StatusOK {
			admitted = true
			continue
		}
		break
	}
	if !admitted {
		t.Fatalf("no request was admitted before the limit: got %d %s", code, body)
	}
	if code != http.StatusTooManyRequests || !strings.Contains(body, "org_budget_exceeded") {
		t.Errorf("after spending past the org limit: got %d %s, want 429 org_budget_exceeded", code, body)
	}
}
