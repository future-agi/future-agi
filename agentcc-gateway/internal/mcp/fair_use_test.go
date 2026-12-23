package mcp

import (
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

func (c *fairUseCounts) AcquireN(checks []redisstate.LeaseCheck, _ string, _ time.Duration) redisstate.LeaseDecision {
	c.mu.Lock()
	defer c.mu.Unlock()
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
	release, d := f.Admit(cc)
	if d != nil {
		t.Fatalf("call refused: %v", d)
	}
	return release
}

// requireFairUseRefusal checks the refusal against the published contract.
func requireFairUseRefusal(t *testing.T, f *FairUse, cc *CallContext, scope string) *Denial {
	t.Helper()
	_, d := f.Admit(cc)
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
				release, d := f.Admit(fairUseCall("org", "a"))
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
