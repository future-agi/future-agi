package main

import (
	"net/http"
	"strings"
	"testing"
	"time"
)

func TestManagedGatewayReadyAfterSpendResponse(t *testing.T) {
	const orgs = `{"org-local":{}}`
	releaseSpend := make(chan struct{})
	g := startOrgIPACLGateway(t, "budgets:\n  enabled: true\n", orgs, "{}", true, releaseSpend)
	g.syncOrgs(t, orgs) // a full config and key refresh has finished
	probe := func() int {
		t.Helper()
		resp, err := http.Get(g.url + "/readyz")
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		return resp.StatusCode
	}
	if got := probe(); got != http.StatusServiceUnavailable {
		t.Fatalf("with spend pending, /readyz = %d, want 503", got)
	}
	close(releaseSpend)
	for deadline := time.Now().Add(5 * time.Second); ; time.Sleep(20 * time.Millisecond) {
		if got := probe(); got == http.StatusOK {
			return
		} else if got != http.StatusServiceUnavailable || time.Now().After(deadline) {
			t.Fatalf("after spend response, /readyz = %d, want 200", got)
		}
	}
}

// Historical spend alone exhausts this budget. The small chat requests while
// the background seed finishes cannot spend the limit within the timeout.
func TestOrgBudgetCountsStartupSpendWithoutGlobalBudgets(t *testing.T) {
	const orgs = `{"org-local":{"budgets":{"enabled":true,"org_limit":100,"hard_limit":true}}}`
	const spend = `{"org-local":{"total_spend":100}}`
	g := startOrgIPACLGateway(t, "", orgs, spend, false, nil)

	for deadline := time.Now().Add(5 * time.Second); ; time.Sleep(50 * time.Millisecond) {
		code, body := orgChat(g.url, "sk-org-local-0001")
		if code == http.StatusTooManyRequests && strings.Contains(body, "org_budget_exceeded") {
			return
		}
		if code != http.StatusOK || time.Now().After(deadline) {
			t.Fatalf("with $100 in historical spend: got %d %s, want 429 org_budget_exceeded", code, body)
		}
	}
}

// An org's own budgets apply whether or not the global budgets are enabled.
// The gateway runs as built (its main, in a child process) with budgets left
// out of its config file, so the global levels are off, and loads org-local's
// settings from a fake control plane: a hard org limit of one micro-dollar.
// A request is admitted and its spend counted, after which the org's requests
// are refused.
func TestOrgBudgetAppliesWithGlobalBudgetsDisabled(t *testing.T) {
	const orgs = `{"org-local":{"budgets":` +
		`{"enabled":true,"org_limit":0.000001,"hard_limit":true}}}`
	g := startOrgIPACLGateway(t, "", orgs, "{}", false, nil)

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
