package mcp

import (
	"context"
	"encoding/json"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/contracts/schematest"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// fairUseCounts counts in one minute that never ends. The gateway's own
// limiter is tested with its wiring (cmd/agentcc): importing it here would
// load the price table into every helper process of this package's tests.
type fairUseCounts struct {
	FairUseCounters
	mu      sync.Mutex
	calls   map[string]int64
	running map[string]int64
	asked   int // how often a place was asked for
}

func (c *fairUseCounts) AllowN(checks []redisstate.LimitCheck) redisstate.LimitDecision {
	c.mu.Lock()
	defer c.mu.Unlock()
	for i, check := range checks {
		if c.calls[check.Key] >= check.Limit {
			checks[i].ResetSeconds = 60
			return redisstate.LimitDecision{Refused: i}
		}
	}
	for _, check := range checks {
		c.calls[check.Key] += check.Cost
	}
	return redisstate.LimitDecision{Allowed: true, Refused: -1}
}

func (c *fairUseCounts) Settle(keys []string, _ redisstate.LimitDecision, delta int64) {
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, key := range keys {
		c.calls[key] += delta
	}
}

func (c *fairUseCounts) AcquireN(checks []redisstate.LeaseCheck, _ string, _ time.Duration) redisstate.LeaseDecision {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.asked++
	for i, check := range checks {
		if c.running[check.Key] >= check.Limit {
			return redisstate.LeaseDecision{Refused: i}
		}
	}
	for _, check := range checks {
		c.running[check.Key]++
	}
	return redisstate.LeaseDecision{Allowed: true, Refused: -1}
}

func (c *fairUseCounts) RenewN([]string, string, time.Duration, bool) {}

func (c *fairUseCounts) ReleaseN(keys []string, _ string, _ bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, key := range keys {
		c.running[key]--
	}
}

func newFairUse(t *testing.T, limits FairUseLimits, next RateLimiter) *FairUse {
	t.Helper()
	return NewFairUse(limits, &fairUseCounts{calls: map[string]int64{}, running: map[string]int64{}}, next)
}

func fairUseCall(org, key string) *CallContext {
	return &CallContext{Principal: Principal{Kind: PrincipalKey, OrgID: org, KeyID: key}}
}

func requireAdmitted(t *testing.T, f *FairUse, cc *CallContext) func() {
	t.Helper()
	release, d := admitFairUse(f, cc)
	if d != nil {
		t.Fatalf("call refused: %v", d)
	}
	return func() {
		cc.Dispatched = true
		release()
	}
}

// admitFairUse passes the limits as a tools/call does: the minute, then the place.
func admitFairUse(f *FairUse, cc *CallContext) (func(), *Denial) {
	release, d := f.Admit(cc)
	if d != nil {
		return nil, d
	}
	leave, d := f.Enter(cc)
	if d != nil {
		release()
		return nil, d
	}
	return func() { leave(); release() }, nil
}

// requireFairUseRefusal checks the refusal against the published contract.
func requireFairUseRefusal(t *testing.T, f *FairUse, cc *CallContext, scope string) *Denial {
	t.Helper()
	_, d := admitFairUse(f, cc)
	if d == nil || d.Code != "tool_rate_limited" {
		t.Fatalf("call over the limit: %v, want tool_rate_limited", d)
	}
	if got := d.Metadata.(map[string]any)["scope"]; got != scope {
		t.Fatalf("refused by %v, want %s", got, scope)
	}
	if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Error", d.Object()); len(errs) > 0 {
		t.Fatalf("refusal breaks mcp-denial-v1: %v", errs)
	}
	return d
}

func TestFairUseCallsAMinute(t *testing.T) {
	t.Run("key", func(t *testing.T) {
		f := newFairUse(t, FairUseLimits{KeyRPM: 2}, noRateLimit{})
		requireAdmitted(t, f, fairUseCall("org", "a"))()
		requireAdmitted(t, f, fairUseCall("org", "a"))()
		d := requireFairUseRefusal(t, f, fairUseCall("org", "a"), "key:a")
		if !strings.Contains(d.Message, "at most 2 a minute for each key") {
			t.Errorf("message = %q", d.Message)
		}
		requireAdmitted(t, f, fairUseCall("org", "b"))()
		requireAdmitted(t, f, fairUseCall("other", "a"))()
	})
	t.Run("organization", func(t *testing.T) {
		f := newFairUse(t, FairUseLimits{OrgRPM: 2}, noRateLimit{})
		requireAdmitted(t, f, fairUseCall("org", "a"))()
		requireAdmitted(t, f, fairUseCall("org", "b"))()
		requireFairUseRefusal(t, f, fairUseCall("org", "c"), "org")
		requireAdmitted(t, f, fairUseCall("other", "a"))()
	})
	t.Run("a call its key refuses does not use up the organization's minute", func(t *testing.T) {
		f := newFairUse(t, FairUseLimits{OrgRPM: 2, KeyRPM: 1}, noRateLimit{})
		requireAdmitted(t, f, fairUseCall("org", "a"))()
		for range 3 {
			requireFairUseRefusal(t, f, fairUseCall("org", "a"), "key:a")
		}
		requireAdmitted(t, f, fairUseCall("org", "b"))()
	})
}

func TestFairUseCallsAtOnce(t *testing.T) {
	f := newFairUse(t, FairUseLimits{MaxConcurrent: 1}, noRateLimit{})
	release := requireAdmitted(t, f, fairUseCall("org", "a"))
	requireFairUseRefusal(t, f, fairUseCall("org", "b"), "concurrency")
	requireAdmitted(t, f, fairUseCall("other", "a"))()
	release()
	requireAdmitted(t, f, fairUseCall("org", "b"))()
}

// A refusal after the call took its place gives the place back, whichever
// limit refused it.
func TestFairUseRefusedCallHoldsNoPlace(t *testing.T) {
	for name, next := range map[string]RateLimiter{"fair use": noRateLimit{}, "the organization's own limit": &w5bRateRefusal{}} {
		t.Run(name, func(t *testing.T) {
			f := newFairUse(t, FairUseLimits{KeyRPM: 1, MaxConcurrent: 1}, next)
			for range 3 {
				release, d := admitFairUse(f, fairUseCall("org", "a"))
				if d != nil && d.Metadata != nil && d.Metadata.(map[string]any)["scope"] == "concurrency" {
					t.Fatalf("an earlier call still holds the place: %v", d)
				}
				if release != nil {
					release()
				}
			}
		})
	}
}

// A call that one limit refuses uses up nothing of the others, so a caller that
// keeps asking leaves its colleagues their calls.
func TestFairUseRefusedCallLeavesTheOthersTheirLimit(t *testing.T) {
	setup := func(t *testing.T, limits FairUseLimits, own int64) (*FairUse, *fairUseCounts, *ownLimit) {
		t.Helper()
		counts := &fairUseCounts{calls: map[string]int64{}, running: map[string]int64{}}
		next := &ownLimit{limit: own, calls: map[string]int64{}}
		return NewFairUse(limits, counts, next), counts, next
	}
	t.Run("refused by the organization's own limit", func(t *testing.T) {
		f, counts, _ := setup(t, FairUseLimits{OrgRPM: 3, MaxConcurrent: 1}, 2)
		for range 2 {
			requireAdmitted(t, f, fairUseCall("org", "a"))()
		}
		asked := counts.asked
		for range 8 {
			if _, d := f.Admit(fairUseCall("org", "a")); d == nil || d.Code != "own_limit" {
				t.Fatalf("call over the own limit: %v", d)
			}
		}
		if counts.asked != asked {
			t.Errorf("refused calls asked for a place %d times", counts.asked-asked)
		}
		requireAdmitted(t, f, fairUseCall("org", "b"))()
	})
	t.Run("refused by its key's minute", func(t *testing.T) {
		f, counts, own := setup(t, FairUseLimits{KeyRPM: 1, MaxConcurrent: 1}, 100)
		requireAdmitted(t, f, fairUseCall("org", "a"))()
		asked := counts.asked
		for range 8 {
			requireFairUseRefusal(t, f, fairUseCall("org", "a"), "key:a")
		}
		if counts.asked != asked {
			t.Errorf("refused calls asked for a place %d times: a colleague's call at that moment is refused", counts.asked-asked)
		}
		if own.calls["a"] != 1 {
			t.Errorf("the own limit counts %d calls of the key, want the 1 that was admitted", own.calls["a"])
		}
	})
	t.Run("refused for too many at once", func(t *testing.T) {
		f, _, own := setup(t, FairUseLimits{OrgRPM: 2, MaxConcurrent: 1}, 2)
		release := requireAdmitted(t, f, fairUseCall("org", "a"))
		for range 8 {
			requireFairUseRefusal(t, f, fairUseCall("org", "b"), "concurrency")
		}
		release()
		if own.calls["b"] != 0 {
			t.Errorf("the own limit counts %d calls of the key, want 0: all were refused", own.calls["b"])
		}
		requireAdmitted(t, f, fairUseCall("org", "b"))()
		requireFairUseRefusal(t, f, fairUseCall("org", "b"), "org") // the admitted ones stay counted
	})
}

// ownLimit is an organization's own limit on each key's calls.
type ownLimit struct {
	limit int64
	calls map[string]int64
}

func (l *ownLimit) Admit(cc *CallContext) (func(), *Denial) {
	if l.calls[cc.Principal.KeyID] >= l.limit {
		return nil, &Denial{Code: "own_limit"}
	}
	l.calls[cc.Principal.KeyID]++
	return func() {
		if !cc.reachedTool() {
			l.calls[cc.Principal.KeyID]--
		}
	}, nil
}

// A tool test from the platform does not use up what the callers share.
func TestFairUseCountsToolTestsApart(t *testing.T) {
	f := newFairUse(t, FairUseLimits{OrgRPM: 1, MaxConcurrent: 1}, noRateLimit{})
	test := &CallContext{Principal: Principal{Kind: PrincipalAdmin, OrgID: "org"}}
	release := requireAdmitted(t, f, test)
	requireAdmitted(t, f, fairUseCall("org", "a"))()
	release()
	requireFairUseRefusal(t, f, test, "org") // limited too
}

// A reload replaces the limits for the next call; 0 turns one off.
func TestFairUseSetLimits(t *testing.T) {
	f := newFairUse(t, FairUseLimits{}, noRateLimit{})
	for range 5 {
		requireAdmitted(t, f, fairUseCall("org", "a"))()
	}
	f.SetLimits(FairUseLimits{KeyRPM: 1})
	requireAdmitted(t, f, fairUseCall("org", "a"))()
	requireFairUseRefusal(t, f, fairUseCall("org", "a"), "key:a")
	f.SetLimits(FairUseLimits{})
	requireAdmitted(t, f, fairUseCall("org", "a"))()
}

// The limits an organization set itself still apply behind the operator's.
func TestFairUseKeepsTheOrganizationsOwnLimits(t *testing.T) {
	own := &w5bRateRefusal{}
	f := newFairUse(t, FairUseLimits{OrgRPM: 100}, own)
	if _, d := f.Admit(fairUseCall("org", "a")); d == nil || own.calls != 1 {
		t.Fatalf("the organization's limiter was asked %d times: %v", own.calls, d)
	}
}

// A tools/call over the limit is refused before it reaches the upstream and is
// recorded as refused by the rate limit; the call before it was served.
func TestFairUseOnAToolsCall(t *testing.T) {
	h := newMeterHarness(t)
	h.onHook(attribute("metadata"))
	deps := h.s.Deps()
	deps.RateLimiter = newFairUse(t, FairUseLimits{OrgRPM: 1, MaxConcurrent: 1}, noRateLimit{})
	h.s.SetDeps(*deps)

	h.call(t, "up_ok", nil)
	if rec := h.sink.only(t); rec.Outcome != OutcomeSuccess {
		t.Fatalf("first call outcome=%q error_code=%q, want success", rec.Outcome, rec.ErrorCode)
	}
	h.sink.reset()

	resp := h.call(t, "up_ok", nil)
	requireInBandRefusalCode(t, resp, "tool_rate_limited")
	requireRefusalRecord(t, h.sink, "metadata", "rate_limit", "tool_rate_limited")
	raw, _ := json.Marshal(resp)
	if !strings.Contains(string(raw), "at most 1 a minute for each organization") {
		t.Errorf("the refusal does not name the limit: %s", raw)
	}
}

// A check that comes after the minute can refuse the call. The caller then keeps
// asking, and leaves the others of its organization their minute and their places.
func TestFairUseCallALaterCheckRefusesIsNotCounted(t *testing.T) {
	for name, tc := range map[string]struct {
		org     string
		refusal string
		tool    string // what the caller asks for
		places  int    // how often its refused calls take a place
	}{
		"the run guard": {org: `{"routing":{"agents":{"envelopes":{"defaults":{"max_calls":1}}}}}`, refusal: CodeEnvelopeExceeded, tool: "up_ok"},
		"the calls per run of a virtual server": {org: `{"mcp":{"virtual_servers":{"vs":{"id":"vs-1","budgets":{"rpm_per_key":3,"max_tool_calls_per_run":1}}}}}`,
			refusal: "tool_budget_exhausted", tool: "up_ok"},
		"the limit per tool of the guardrails": {org: `{"mcp":{"guardrails":{"enabled":true,"tool_rate_limits":{"up_big":1}}}}`, refusal: "tool_rate_limited", tool: "up_big", places: 9},
	} {
		t.Run(name, func(t *testing.T) {
			h := newMeterHarness(t)
			org, key, run := orgConfig(t, tc.org), "a", "run-a"
			base := attribute("")
			h.onHook(func(hook string, cc *CallContext) {
				base(hook, cc)
				switch hook {
				case hookResolvePrincipal:
					cc.Principal.KeyID = key
				case hookParseAgent:
					cc.Agent.RunID = run
				case hookCheckRateLimit:
					cc.OrgConfig, cc.VirtualServer = org, "vs-1"
				}
			})
			counts := &fairUseCounts{calls: map[string]int64{}, running: map[string]int64{}}
			own := NewToolLimits(redisstate.NewMemoryToolCallCounts())
			fixedNow := time.Now()
			deps := h.s.Deps()
			deps.Clock = func() time.Time { return fixedNow }
			deps.RateLimiter = NewFairUse(FairUseLimits{OrgRPM: 4, MaxConcurrent: 1}, counts, own)
			deps.ToolBudget, deps.RunGuard = own, NewRunGuard(RunGuardConfig{Calls: redisstate.NewMemoryToolCallCounts()})
			h.s.SetDeps(*deps)
			served := func(caller, in, tool string) {
				t.Helper()
				key, run = caller, in
				h.sink.reset()
				h.call(t, tool, nil)
				if rec := h.sink.only(t); rec.Outcome != OutcomeSuccess {
					t.Fatalf("call of %s in %s: outcome=%q error_code=%q, want success", caller, in, rec.Outcome, rec.ErrorCode)
				}
			}

			served("a", "run-a", tc.tool)
			asked := counts.asked
			for range 9 {
				h.sink.reset()
				h.call(t, tc.tool, nil)
				if rec := h.sink.only(t); rec.Outcome != OutcomeDenied || rec.ErrorCode != tc.refusal {
					t.Fatalf("call past the limit: outcome=%q error_code=%q, want %s", rec.Outcome, rec.ErrorCode, tc.refusal)
				}
			}
			if got := counts.asked - asked; got != tc.places {
				t.Errorf("the refused calls took a place %d times, want %d", got, tc.places)
			}
			// Three of the four calls a minute are left. The caller has two of its own
			// three on the virtual server.
			served("b", "run-b1", "up_ok")
			served("a", "run-a2", "up_ok")
			served("a", "run-a3", "up_ok")
			key, run = "b", "run-b2"
			raw, _ := json.Marshal(h.call(t, "up_ok", nil))
			if !strings.Contains(string(raw), "at most 4 a minute for each organization") {
				t.Errorf("the fifth call that would reach a tool: %s", raw)
			}
		})
	}
}

func TestOrgToolRateLimitUsesInjectedClock(t *testing.T) {
	now := time.Date(2026, 12, 1, 12, 0, 59, 0, time.UTC)
	s := NewServer(ServerConfig{Separator: "_"})
	t.Cleanup(s.Close)
	deps := s.Deps()
	deps.Clock = func() time.Time { return now }
	s.SetDeps(*deps)

	g := orgConfig(t, `{"mcp":{"guardrails":{"enabled":true,"tool_rate_limits":{"up_big":1}}}}`).MCP.Guardrails
	if s.checkOrgToolRateLimit("org-1", g, "up_big", "up", "big") {
		t.Fatal("first call in minute was unexpectedly rate-limited")
	}
	if !s.checkOrgToolRateLimit("org-1", g, "up_big", "up", "big") {
		t.Fatal("second call in same frozen minute should be rate-limited")
	}
	now = now.Add(time.Second) // crosses minute boundary
	if s.checkOrgToolRateLimit("org-1", g, "up_big", "up", "big") {
		t.Fatal("first call in next minute should be admitted")
	}
}

// The place is asked for in the step of the budgets. A refusal is one of the rate
// limit all the same, in the answer and in the record.
func TestFairUseRefusedPlaceIsRecordedAsRateLimit(t *testing.T) {
	h := newMeterHarness(t)
	h.onHook(attribute("metadata"))
	counts := &fairUseCounts{calls: map[string]int64{}, running: map[string]int64{redisstate.OrgScopeKey("org-a", "conc"): 1}}
	deps := h.s.Deps()
	deps.RateLimiter = NewFairUse(FairUseLimits{MaxConcurrent: 1}, counts, noRateLimit{})
	h.s.SetDeps(*deps)

	requireInBandRefusalCode(t, h.call(t, "up_ok", nil), "tool_rate_limited")
	requireRefusalRecord(t, h.sink, "metadata", "rate_limit", "tool_rate_limited")
}

// A request that is sent to a tool server outside MCP takes from the same limits.
func TestFairUseCountsARequestOutsideMCP(t *testing.T) {
	ask := func(f *FairUse, org, key string) (func(bool), *Denial) {
		return f.AdmitRequest(context.Background(), fairUseCall(org, key).Principal, func() *Denial { return nil })
	}
	t.Run("one minute with the tool calls", func(t *testing.T) {
		f := newFairUse(t, FairUseLimits{OrgRPM: 2}, noRateLimit{})
		requireAdmitted(t, f, fairUseCall("a", "k1"))()
		done, d := ask(f, "a", "k2")
		if d != nil {
			t.Fatal(d)
		}
		done(true)
		requireFairUseRefusal(t, f, fairUseCall("a", "k3"), "org")
		if _, d := ask(f, "a", "k2"); d == nil || d.Code != "tool_rate_limited" {
			t.Fatalf("the third call of the minute: %v, want tool_rate_limited", d)
		}
		if _, d := ask(f, "b", "k9"); d != nil {
			t.Fatalf("another organization: %v", d)
		}
	})
	t.Run("one that was not sent does not count", func(t *testing.T) {
		f := newFairUse(t, FairUseLimits{KeyRPM: 1}, noRateLimit{})
		for range 3 {
			done, d := ask(f, "a", "k1")
			if d != nil {
				t.Fatal(d)
			}
			done(false)
		}
		requireAdmitted(t, f, fairUseCall("a", "k1"))()
		requireFairUseRefusal(t, f, fairUseCall("a", "k1"), "key:k1")
	})
	t.Run("one place with the tool calls", func(t *testing.T) {
		f := newFairUse(t, FairUseLimits{OrgRPM: 3, MaxConcurrent: 1}, noRateLimit{})
		done, d := ask(f, "a", "k1")
		if d != nil {
			t.Fatal(d)
		}
		requireFairUseRefusal(t, f, fairUseCall("a", "k2"), "concurrency")
		done(true)
		leave := requireAdmitted(t, f, fairUseCall("a", "k2"))
		if _, d := ask(f, "a", "k1"); d == nil {
			t.Fatal("a second request ran beside the one place")
		}
		leave()
		// The refused ones gave their minute back: this is the third of three.
		if _, d := ask(f, "a", "k1"); d != nil {
			t.Fatal(d)
		}
	})
	t.Run("the credential is read after the minute and before the place", func(t *testing.T) {
		counts := &fairUseCounts{calls: map[string]int64{}, running: map[string]int64{}}
		f, minute := NewFairUse(FairUseLimits{OrgRPM: 1, MaxConcurrent: 1}, counts, noRateLimit{}), redisstate.OrgScopeKey("a", "rpm")
		none := &Denial{HTTPStatus: 409, Code: "connector_not_connected"}
		done, d := f.AdmitRequest(context.Background(), fairUseCall("a", "k1").Principal, func() *Denial {
			if counts.calls[minute] != 1 || counts.asked != 0 {
				t.Errorf("read with %d in the minute after %d places were asked for, want 1 and 0", counts.calls[minute], counts.asked)
			}
			return none
		})
		if d != none || done != nil || counts.calls[minute] != 0 || counts.asked != 0 {
			t.Fatalf("without a credential: %v, %d left in the minute, %d places asked for", d, counts.calls[minute], counts.asked)
		}
		counts.calls[minute] = 1
		if _, d := f.AdmitRequest(context.Background(), fairUseCall("a", "k1").Principal, func() *Denial {
			t.Error("a request over the limit read the credential")
			return nil
		}); d == nil || d.Code != "tool_rate_limited" {
			t.Fatalf("over the limit: %v, want tool_rate_limited", d)
		}
	})
}
