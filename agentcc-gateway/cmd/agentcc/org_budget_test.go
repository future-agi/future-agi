package main

import (
	"net/http"
	"strings"
	"testing"
	"time"
)

// Historical spend alone exhausts this budget. The small chat requests while
// the background seed finishes cannot spend the limit within the timeout.
func TestOrgBudgetCountsStartupSpendWithoutGlobalBudgets(t *testing.T) {
	const orgs = `{"org-local":{` + orgIPACLProvider + `"budgets":{"enabled":true,"org_limit":100,"hard_limit":true}}}`
	const spend = `{"org-local":{"total_spend":100}}`
	g := startOrgIPACLGatewayWithSpend(t, "", orgs, spend, false)

	for deadline := time.Now().Add(5 * time.Second); ; time.Sleep(50 * time.Millisecond) {
		code, body := orgChat(g.url, "sk-org-local-0001")
		if code == http.StatusTooManyRequests && strings.Contains(body, "org_budget_exceeded") {
			return
		}
		if code == http.StatusServiceUnavailable && strings.Contains(body, "gateway_starting") {
			continue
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
	const orgs = `{"org-local":{` + orgIPACLProvider + `"budgets":` +
		`{"enabled":true,"org_limit":0.000001,"hard_limit":true}}}`
	g := startOrgIPACLGatewayWithSpend(t, "", orgs, "{}", false)

	// The org settings land in the store just after they are served, and the
	// first admitted request has to be counted before the limit is reached.
	admitted := false
	code, body := 0, ""
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(50 * time.Millisecond) {
		code, body = orgChat(g.url, "sk-org-local-0001")
		if code == http.StatusServiceUnavailable && strings.Contains(body, "gateway_starting") {
			continue
		}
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

// A budget that a config sync switches on in the middle of a period counts what
// the org spent before, read with a request for that org alone.
func TestOrgBudgetSwitchedOnBySyncReadsThatOrgsSpend(t *testing.T) {
	const off = `{"org-local":{` + orgIPACLProvider + `"budgets":{"enabled":false}}}`
	const on = `{"org-local":{` + orgIPACLProvider + `"budgets":{"enabled":true,"org_limit":100,"hard_limit":true}}}`
	g := startOrgIPACLGatewayWithSpend(t, "", off, `{"org-local":{"total_spend":100}}`, true)
	const read = "org_id=org-local&period=monthly"
	if _, early := g.reads.Load(read); early {
		t.Fatal("the org's spend was read before it had a budget")
	}
	g.syncOrgs(t, on)
	waitFor(t, "a spend read for the changed org", 5*time.Second, func() bool {
		_, ok := g.reads.Load(read)
		return ok
	})
	waitFor(t, "the budget to refuse", 5*time.Second, func() bool {
		code, body := orgChat(g.url, "sk-org-local-0001")
		return code == http.StatusTooManyRequests && strings.Contains(body, "org_budget_exceeded")
	})
}
