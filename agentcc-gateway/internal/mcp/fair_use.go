package mcp

import (
	"fmt"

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

// FairUse admits a tool call under the operator's limits, then under next,
// the limits the organization set itself. An organization can so lower the
// operator's limits and never raise them.
type FairUse struct {
	limits   FairUseLimits
	counters FairUseCounters
	next     RateLimiter
}

func NewFairUse(limits FairUseLimits, counters FairUseCounters, next RateLimiter) *FairUse {
	return &FairUse{limits: limits, counters: counters, next: next}
}

func (f *FairUse) Admit(cc *CallContext) (func(), *Denial) {
	leave, d := f.enter(cc)
	if d != nil {
		return nil, d
	}
	if d := f.count(cc); d != nil {
		leave()
		return nil, d
	}
	release, d := f.next.Admit(cc)
	if d != nil {
		leave()
		return release, d
	}
	return func() {
		if release != nil {
			release()
		}
		leave()
	}, nil
}

// enter takes the call's place among the organization's running calls.
func (f *FairUse) enter(cc *CallContext) (func(), *Denial) {
	if f.limits.MaxConcurrent <= 0 {
		return func() {}, nil
	}
	key := redisstate.OrgScopeKey(cc.Principal.OrgID, "conc")
	id := ulid.Make().String()
	lease := f.counters.AcquireN([]redisstate.LeaseCheck{{Key: key, Limit: int64(f.limits.MaxConcurrent)}}, id, redisstate.DefaultLeaseTTL)
	if !lease.Allowed {
		return nil, fairUseDenial("concurrency", f.limits.MaxConcurrent, 1, 1,
			fmt.Sprintf("Too many tool calls at once: this gateway runs at most %d for each organization. Try again when one has finished.", f.limits.MaxConcurrent))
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
// neither when one of them is full.
func (f *FairUse) count(cc *CallContext) *Denial {
	org := cc.Principal.OrgID
	var checks []redisstate.LimitCheck
	var scopes, whose []string
	if f.limits.KeyRPM > 0 {
		who := cc.Principal.KeyID
		if who == "" {
			who = approvalOwner(cc.Principal)
		}
		checks = append(checks, redisstate.LimitCheck{Key: redisstate.OrgEntityKey(org, "key", who, "rpm"), Limit: int64(f.limits.KeyRPM), Cost: 1})
		scopes, whose = append(scopes, "key:"+who), append(whose, "each key")
	}
	if f.limits.OrgRPM > 0 {
		checks = append(checks, redisstate.LimitCheck{Key: redisstate.OrgScopeKey(org, "rpm"), Limit: int64(f.limits.OrgRPM), Cost: 1})
		scopes, whose = append(scopes, "org"), append(whose, "each organization")
	}
	decision := f.counters.AllowN(checks)
	if decision.Allowed {
		return nil
	}
	i := decision.Refused
	limit, retry := int(checks[i].Limit), checks[i].ResetSeconds
	return fairUseDenial(scopes[i], limit, int(redisstate.RPMWindowSeconds), retry,
		fmt.Sprintf("Tool rate limit reached: at most %d a minute for %s on this gateway. Try again in ~%ds", limit, whose[i], retry))
}

func fairUseDenial(scope string, limit, window, retry int, message string) *Denial {
	return &Denial{Type: models.ErrTypeRateLimit, Code: "tool_rate_limited", Message: message,
		Metadata: map[string]any{"scope": scope, "limit": limit, "window_s": window, "retry_after_s": retry}}
}
