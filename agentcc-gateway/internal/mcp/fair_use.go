package mcp

import (
	"fmt"
	"sync/atomic"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/oklog/ulid/v2"
)

// FairUseLimits are the operator's limits on tool calls (mcp.fair_use). Each
// applies to every organization; 0 is no limit.
type FairUseLimits struct {
	OrgRPM        int // an organization's calls a minute, every key together
	KeyRPM        int // one key's calls a minute
	MaxConcurrent int // an organization's calls running at once
}

// Set reports whether any limit is set.
func (l FairUseLimits) Set() bool { return l.OrgRPM > 0 || l.KeyRPM > 0 || l.MaxConcurrent > 0 }

// FairUseCounters is what the limits are counted on: the gateway's rate
// limiter, shared by the replicas over Redis, or held by one replica when
// there is no Redis or it does not answer.
type FairUseCounters interface {
	redisstate.MultiLimiter
	redisstate.MultiConcurrencyLimiter
}

// FairUse admits a tool call under next, the limits the organization set itself,
// and under the operator's. An organization can so lower the operator's limits
// and never raise them. A call that any of them refuses is counted by none, so
// it takes nothing from the callers that share a limit with it.
type FairUse struct {
	limits   atomic.Pointer[FairUseLimits]
	counters FairUseCounters
	next     RateLimiter
}

func NewFairUse(limits FairUseLimits, counters FairUseCounters, next RateLimiter) *FairUse {
	f := &FairUse{counters: counters, next: next}
	f.SetLimits(limits)
	return f
}

// SetLimits replaces the limits, for the next call on (a config reload).
func (f *FairUse) SetLimits(limits FairUseLimits) { f.limits.Store(&limits) }

// rateGiver is a RateLimiter that can take back what its Admit counted.
type rateGiver interface{ GiveBack(cc *CallContext) }

func (f *FairUse) Admit(cc *CallContext) (func(), *Denial) {
	// The organization's own limits come first: what they refuse then never
	// touches a shared count, not even for a moment.
	release, d := f.next.Admit(cc)
	if d != nil {
		return release, d
	}
	limits := *f.limits.Load()
	refuse := func(d *Denial) (func(), *Denial) {
		if release != nil {
			release()
		}
		if next, ok := f.next.(rateGiver); ok {
			next.GiveBack(cc)
		}
		return nil, d
	}
	// The minute comes before the place: a caller over its minute that keeps
	// asking then takes no place from another.
	giveBack, d := f.count(cc, limits)
	if d != nil {
		return refuse(d)
	}
	leave, d := f.enter(cc, limits.MaxConcurrent)
	if d != nil {
		giveBack()
		return refuse(d)
	}
	return func() {
		if release != nil {
			release()
		}
		leave()
	}, nil
}

// sharedKey is the counter that an organization's calls share. The tool tests of
// its admins have one of their own, so they leave the callers their limit.
func sharedKey(p Principal, unit string) string {
	if p.Kind == PrincipalAdmin {
		return redisstate.OrgEntityKey(p.OrgID, "admin", "test", unit)
	}
	return redisstate.OrgScopeKey(p.OrgID, unit)
}

// enter takes the call's place among the organization's running calls.
func (f *FairUse) enter(cc *CallContext, limit int) (func(), *Denial) {
	if limit <= 0 {
		return func() {}, nil
	}
	key := sharedKey(cc.Principal, "conc")
	id := ulid.Make().String()
	lease := f.counters.AcquireN([]redisstate.LeaseCheck{{Key: key, Limit: int64(limit)}}, id, redisstate.DefaultLeaseTTL)
	if !lease.Allowed {
		return nil, fairUseDenial("concurrency", limit, 1, 1,
			fmt.Sprintf("Too many tool calls at once: this gateway runs at most %d for each organization. Try again when one has finished.", limit))
	}
	// The place is kept while the request runs. A call parked to wait for an
	// answer is not running: its finalizers run much later, so the place then
	// ends by itself (DefaultLeaseTTL).
	stop := redisstate.StartLeaseKeepalive(cc.Context(), f.counters, []string{key}, id, lease.Local, redisstate.DefaultLeaseTTL, redisstate.DefaultLeaseRenewInterval)
	return func() {
		stop()
		f.counters.ReleaseN([]string{key}, id, lease.Local)
	}, nil
}

// count adds the call to the minute of its key and its organization, or to
// neither when one of them is full. giveBack takes it out of both again.
func (f *FairUse) count(cc *CallContext, limits FairUseLimits) (giveBack func(), d *Denial) {
	org := cc.Principal.OrgID
	var checks []redisstate.LimitCheck
	var keys, scopes, whose []string
	add := func(key string, limit int, scope, who string) {
		checks = append(checks, redisstate.LimitCheck{Key: key, Limit: int64(limit), Cost: 1})
		keys, scopes, whose = append(keys, key), append(scopes, scope), append(whose, who)
	}
	if limits.KeyRPM > 0 {
		who := cc.Principal.KeyID
		if who == "" {
			who = approvalOwner(cc.Principal)
		}
		add(redisstate.OrgEntityKey(org, "key", who, "rpm"), limits.KeyRPM, "key:"+who, "each key")
	}
	if limits.OrgRPM > 0 {
		add(sharedKey(cc.Principal, "rpm"), limits.OrgRPM, "org", "each organization")
	}
	if len(checks) == 0 {
		return func() {}, nil
	}
	decision := f.counters.AllowN(checks)
	if decision.Allowed {
		return func() { f.counters.Settle(keys, decision.Window, -1, decision.Local) }, nil
	}
	i := decision.Refused
	limit, retry := int(checks[i].Limit), checks[i].ResetSeconds
	return nil, fairUseDenial(scopes[i], limit, int(redisstate.RPMWindowSeconds), retry,
		fmt.Sprintf("Tool rate limit reached: at most %d a minute for %s on this gateway. Try again in ~%ds", limit, whose[i], retry))
}

func fairUseDenial(scope string, limit, window, retry int, message string) *Denial {
	return &Denial{Type: models.ErrTypeRateLimit, Code: "tool_rate_limited", Message: message,
		Metadata: map[string]any{"scope": scope, "limit": limit, "window_s": window, "retry_after_s": retry}}
}
