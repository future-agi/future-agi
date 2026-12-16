package guardrails

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A guardrail check that errors or times out fails closed by default: a node
// whose config leaves guardrails.fail_open unset, serving an org that set no
// fail_open of its own, blocks the request. An operator's explicit
// fail_open: true still lets such a request through, and an org's own
// fail_open, true or false, still wins over the node's.

// failClosedPlugin builds the plugin as cmd/agentcc does: an engine from the
// node's guardrails config (config.DefaultConfig() unless setNodeOpen changes
// it), and the org's guardrail config from the tenant store.
func failClosedPlugin(t *testing.T, setNodeOpen *bool, org *tenant.GuardrailConfig, checks ...Guardrail) *GuardrailPlugin {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Guardrails.Enabled = true
	if setNodeOpen != nil {
		cfg.Guardrails.FailOpen = *setNodeOpen
	}
	registry := map[string]Guardrail{}
	for _, g := range checks {
		registry[g.Name()] = g
	}
	store := tenant.NewStore()
	store.Set("org-th3967", &tenant.OrgConfig{Guardrails: org})
	return NewPlugin(NewEngine(cfg.Guardrails, registry), registry, nil, nil, store)
}

func failClosedOrg(failOpen *bool, name string) *tenant.GuardrailConfig {
	return &tenant.GuardrailConfig{FailOpen: failOpen, TimeoutMs: 20, Checks: map[string]*tenant.GuardrailCheck{
		name: {Enabled: true, Action: "block", ConfidenceThreshold: 0.5},
	}}
}

func failClosedErroringCheck(calls *atomic.Int32) Guardrail {
	return &r7iCountingCheck{name: "erroring-check", calls: calls,
		result: &CheckResult{Err: errors.New("guardrail backend unavailable")}}
}

func failClosedTimingOutCheck(calls *atomic.Int32) Guardrail {
	return &r7iCountingCheck{name: "slow-check", calls: calls, delay: 300 * time.Millisecond,
		result: &CheckResult{Pass: true}}
}

func TestFailClosedDefaultNodeConfigDoesNotFailOpen(t *testing.T) {
	if config.DefaultConfig().Guardrails.FailOpen {
		t.Fatal("config.DefaultConfig().Guardrails.FailOpen = true, want false: a guardrail check that errors or times out must fail closed by default")
	}
}

func TestFailClosedByDefaultWhenAGuardrailCheckErrorsOrTimesOut(t *testing.T) {
	yes, no := true, false
	for _, tc := range []struct {
		name        string
		nodeOpen    *bool // nil: the node config sets no fail_open (the default)
		orgOpen     *bool // nil: the org set none
		check       func(*atomic.Int32) Guardrail
		wantBlocked bool
	}{
		{"(a) node default, org unset, check errors", nil, nil, failClosedErroringCheck, true},
		{"(b) node default, org unset, check times out", nil, nil, failClosedTimingOutCheck, true},
		{"(c) node fail_open true, org unset, check errors", &yes, nil, failClosedErroringCheck, false},
		{"(c) node fail_open true, org unset, check times out", &yes, nil, failClosedTimingOutCheck, false},
		{"(d) node default, org fail_open true, check errors", nil, &yes, failClosedErroringCheck, false},
		{"(d) node default, org fail_open true, check times out", nil, &yes, failClosedTimingOutCheck, false},
		{"(e) node fail_open true, org false, check errors", &yes, &no, failClosedErroringCheck, true},
		{"(e) node fail_open true, org false, check times out", &yes, &no, failClosedTimingOutCheck, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			check := tc.check(&calls)
			plugin := failClosedPlugin(t, tc.nodeOpen, failClosedOrg(tc.orgOpen, check.Name()), check)
			rc := newOrgThresholdPluginTestRequestContext()
			defer rc.Release()
			result := plugin.ProcessRequest(context.Background(), rc)
			if calls.Load() == 0 {
				t.Fatal("the org's guardrail check never ran")
			}
			if blocked := result.Action != pipeline.Continue; blocked != tc.wantBlocked {
				t.Fatalf("blocked = %v, want %v", blocked, tc.wantBlocked)
			}
		})
	}
}
