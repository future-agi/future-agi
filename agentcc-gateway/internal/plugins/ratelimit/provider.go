package ratelimit

import (
	"context"
	"errors"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type providerSlotHold struct {
	tpmKey        string
	decision      redisstate.LimitDecision
	leaseKey      string
	leaseID       string
	leaseLocal    bool
	stopKeepalive func()
}

// ProviderHold owns the provider-level rate-limit reservations and concurrency
// leases acquired for one upstream dispatch attempt (both org-level and
// operator-level when configured).
type ProviderHold struct {
	plugin   *Plugin
	estimate int64
	org      *providerSlotHold
	operator *providerSlotHold
	once     sync.Once
}

// Attach binds this provider hold to rc so ProcessResponse (or rc's exit
// finalizer) settles provider TPM to actual usage and releases provider
// concurrency leases exactly once.
func (h *ProviderHold) Attach(rc *models.RequestContext) {
	if h == nil || rc == nil {
		return
	}
	st := h.plugin.getOrInitState(rc)
	st.mu.Lock()
	prev := st.providerHold
	st.providerHold = h
	st.mu.Unlock()
	if prev != nil && prev != h {
		prev.Rollback()
	}
}

// Rollback immediately releases provider concurrency leases and refunds the
// pre-request TPM reservation when an admitted attempt fails upstream before
// failover tries the next candidate.
func (h *ProviderHold) Rollback() {
	if h == nil {
		return
	}
	h.once.Do(func() {
		h.releaseSlot(h.operator, -h.estimate)
		h.releaseSlot(h.org, -h.estimate)
	})
}

func (h *ProviderHold) settle(rc *models.RequestContext, fromPostPlugin bool) {
	if h == nil {
		return
	}
	h.once.Do(func() {
		delta := int64(0)
		if used, known := usedTokens(rc); known {
			delta = used - h.estimate
		} else if shouldRefundEstimate(rc, fromPostPlugin) {
			delta = -h.estimate
		}
		h.releaseSlot(h.operator, delta)
		h.releaseSlot(h.org, delta)
	})
}

func (h *ProviderHold) releaseSlot(s *providerSlotHold, tpmDelta int64) {
	if s == nil {
		return
	}
	if s.stopKeepalive != nil {
		s.stopKeepalive()
	}
	if s.leaseKey != "" {
		h.plugin.releaseLeases([]string{s.leaseKey}, s.leaseID, s.leaseLocal)
		h.plugin.activeLeases.Add(-1)
	}
	if s.tpmKey != "" && tpmDelta != 0 {
		h.plugin.multi.Settle([]string{s.tpmKey}, s.decision, tpmDelta)
	}
}

func (p *Plugin) operatorProviderBucket(providerID string) tenant.RateLimitBucket {
	p.mu.RLock()
	b := p.operatorProviders[providerID]
	p.mu.RUnlock()
	return b
}

// AdmitProviderCapacity enforces org-level (rate_limiting.providers /
// defaults.provider) and, for operator-owned providers only (orgOwned == false),
// operator-level (config.yaml providers.<id>.rate_limit) limits for providerID
// at candidate dispatch time. BYOK / org-owned traffic never consumes or gets
// refused by the operator's shared {prov:<id>} bucket. Org-level keys use the
// {org:<orgID>} hash tag and operator-level keys use {prov:<providerID>} so
// Redis Cluster never executes cross-slot Lua scripts.
//
// On saturation it returns a 429 *models.APIError carrying
// x-agentcc-ratelimit-scope: provider:<id> so failover can exclude this target
// and try the next candidate, returning 429 only if every candidate is full.
func (p *Plugin) AdmitProviderCapacity(ctx context.Context, rc *models.RequestContext, providerID string, orgOwned bool) (*ProviderHold, *models.APIError) {
	if p == nil || !p.cfg.Enabled || rc == nil || providerID == "" {
		return nil, nil
	}

	orgID := requestOrgID(rc)
	orgRL := p.resolveOrgConfig(rc, orgID)
	var orgBucket tenant.RateLimitBucket
	if orgRL != nil && orgID != "" {
		orgBucket = orgRL.ResolveBucket(tenant.RateLimitScopeProvider, providerID)
	}
	var opBucket tenant.RateLimitBucket
	if !orgOwned {
		opBucket = p.operatorProviderBucket(providerID)
	}
	if orgBucket.IsZero() && opBucket.IsZero() {
		return nil, nil
	}

	byEstimate := p.admitsByEstimate(orgID)
	var estimate int64
	if orgBucket.TPM > 0 || opBucket.TPM > 0 {
		estimate = p.heldTokens(ctx, rc, orgRL, byEstimate)
	}

	scopeHeader := "provider:" + providerID
	var orgHold *providerSlotHold
	if !orgBucket.IsZero() {
		var apiErr *models.APIError
		orgHold, apiErr = p.admitProviderBucket(
			ctx, rc, scopeHeader, orgBucket, estimate, byEstimate,
			redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeProvider, providerID, "rpm"),
			redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeProvider, providerID, "rps"),
			redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeProvider, providerID, "tpm"),
			redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeProvider, providerID, "conc"),
		)
		if apiErr != nil {
			return nil, apiErr
		}
	}

	var opHold *providerSlotHold
	if !opBucket.IsZero() {
		var apiErr *models.APIError
		opHold, apiErr = p.admitProviderBucket(
			ctx, rc, scopeHeader, opBucket, estimate, byEstimate,
			redisstate.ProviderGlobalKey(providerID, "rpm"),
			redisstate.ProviderGlobalKey(providerID, "rps"),
			redisstate.ProviderGlobalKey(providerID, "tpm"),
			redisstate.ProviderGlobalKey(providerID, "conc"),
		)
		if apiErr != nil {
			if orgHold != nil {
				(&ProviderHold{plugin: p, estimate: estimate, org: orgHold}).Rollback()
			}
			return nil, apiErr
		}
	}

	if orgHold == nil && opHold == nil {
		return nil, nil
	}
	return &ProviderHold{
		plugin:   p,
		estimate: estimate,
		org:      orgHold,
		operator: opHold,
	}, nil
}

func (p *Plugin) admitProviderBucket(
	ctx context.Context,
	rc *models.RequestContext,
	scopeHeader string,
	bucket tenant.RateLimitBucket,
	estimate int64,
	byEstimate bool,
	rpmKey, rpsKey, tpmKey, concKey string,
) (*providerSlotHold, *models.APIError) {
	var leaseID string
	var leaseLocal bool
	if bucket.MaxConcurrent > 0 {
		leaseID = newLeaseID()
		lc := []redisstate.LeaseCheck{{Key: concKey, Limit: int64(bucket.MaxConcurrent)}}
		ld := p.acquireLeases(lc, leaseID)
		if !ld.Allowed {
			return nil, rateLimitExceeded(limitProviderConc, scopeHeader, dimConcurrency, lc[0].Limit, lc[0].Remaining, 1)
		}
		leaseLocal = ld.Local
	}

	var checks []redisstate.LimitCheck
	var metas []checkMeta
	if bucket.RPM > 0 {
		checks = append(checks, redisstate.LimitCheck{Key: rpmKey, Limit: int64(bucket.RPM), Cost: 1, WindowSeconds: redisstate.RPMWindowSeconds})
		metas = append(metas, checkMeta{name: limitProviderRPM, scopeKind: tenant.RateLimitScopeProvider, scopeHeader: scopeHeader, dimension: dimRPM})
	}
	if bucket.RPS > 0 {
		checks = append(checks, redisstate.LimitCheck{Key: rpsKey, Limit: int64(bucket.RPS), Cost: 1, WindowSeconds: redisstate.RPSWindowSeconds})
		metas = append(metas, checkMeta{name: limitProviderRPS, scopeKind: tenant.RateLimitScopeProvider, scopeHeader: scopeHeader, dimension: dimRPS})
	}
	if bucket.TPM > 0 {
		checks = append(checks, redisstate.LimitCheck{Key: tpmKey, Limit: int64(bucket.TPM), Cost: estimate, WindowSeconds: redisstate.RPMWindowSeconds, Strict: byEstimate})
		metas = append(metas, checkMeta{name: limitProviderTPM, scopeKind: tenant.RateLimitScopeProvider, scopeHeader: scopeHeader, dimension: dimTPM})
	}

	var d redisstate.LimitDecision
	if len(checks) > 0 {
		d = p.multi.AllowN(checks)
		if d.Local {
			p.recordRedisFallback("allow")
		}
		if !d.Allowed {
			if leaseID != "" {
				p.releaseLeases([]string{concKey}, leaseID, leaseLocal)
			}
			c := checks[d.Refused]
			m := metas[d.Refused]
			if c.Strict && c.Cost > c.Limit {
				return nil, oversizedTokenLimitExceeded(m.name, scopeHeader, c.Limit, c.Cost, false)
			}
			return nil, rateLimitExceeded(m.name, scopeHeader, m.dimension, c.Limit, c.Remaining, c.ResetSeconds)
		}
	}

	slot := &providerSlotHold{}
	if bucket.TPM > 0 {
		slot.tpmKey = tpmKey
		slot.decision = d
	}
	if leaseID != "" {
		slot.leaseKey = concKey
		slot.leaseID = leaseID
		slot.leaseLocal = leaseLocal
		p.activeLeases.Add(1)
		if p.multiConc != nil {
			keepaliveCtx, cancelKeepalive := context.WithTimeout(context.WithoutCancel(ctx), maxLeaseKeepaliveDuration)
			stopLoop := redisstate.StartLeaseKeepalive(
				keepaliveCtx, p.multiConc, []string{concKey}, leaseID, leaseLocal,
				redisstate.DefaultLeaseTTL, redisstate.DefaultLeaseRenewInterval,
			)
			slot.stopKeepalive = func() {
				stopLoop()
				cancelKeepalive()
			}
		}
	}
	if slot.tpmKey == "" && slot.leaseKey == "" {
		return nil, nil
	}
	return slot, nil
}

// RefusalDimension extracts the rate-limit dimension ("rpm"|"tpm"|"rps"|"concurrency")
// from a rate-limit APIError's metadata, if present.
func RefusalDimension(err error) string {
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr == nil {
		return ""
	}
	if m, ok := apiErr.Metadata.(map[string]any); ok {
		if dim, ok := m["dimension"].(string); ok {
			return dim
		}
	}
	return ""
}

// RefusalScope extracts the rate-limit scope (e.g. "provider:openai") from a
// rate-limit APIError's metadata or headers, if present.
func RefusalScope(err error) string {
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr == nil {
		return ""
	}
	if m, ok := apiErr.Metadata.(map[string]any); ok {
		if scope, ok := m["scope"].(string); ok && scope != "" {
			return scope
		}
	}
	if apiErr.Headers != nil {
		return apiErr.Headers["x-agentcc-ratelimit-scope"]
	}
	return ""
}

// RecordProviderRejection records metrics and request metadata when a
// provider-level 429 is returned to the caller (all candidates exhausted or
// single direct provider saturated). Idempotent per RequestContext so layered
// fallback boundaries never double-count; successful failovers do not call it.
func (p *Plugin) RecordProviderRejection(rc *models.RequestContext, err error) {
	if p == nil || err == nil {
		return
	}
	dim := RefusalDimension(err)
	if dim == "" {
		return
	}
	if rc != nil {
		st := p.getOrInitState(rc)
		st.mu.Lock()
		already := st.providerRejectionRecorded
		st.providerRejectionRecorded = true
		st.mu.Unlock()
		if already {
			return
		}
	}
	p.recordRejection(tenant.RateLimitScopeProvider, dim)
	if scope := RefusalScope(err); scope != "" {
		stampRejectionMetadata(rc, scope, dim)
	}
}

// BucketUsage reports configured limits alongside current live usage for one
// scope or entity.
type BucketUsage struct {
	Limits tenant.RateLimitBucket `json:"limits"`
	Usage  DimensionUsage         `json:"usage"`
}

// DimensionUsage holds point-in-time counts across all four dimensions.
type DimensionUsage struct {
	RPM              int64 `json:"rpm"`
	TPM              int64 `json:"tpm"`
	RPS              int64 `json:"rps"`
	ActiveConcurrent int64 `json:"active_concurrent"`

	// When each count's window ends as enforcement has it, zero while none is open.
	RPMResetAt time.Time `json:"-"`
	TPMResetAt time.Time `json:"-"`
	RPSResetAt time.Time `json:"-"`
}

// takeFuller sets each count of u to that of o where o's is higher.
func (u *DimensionUsage) takeFuller(o DimensionUsage) {
	if o.RPM > u.RPM {
		u.RPM, u.RPMResetAt = o.RPM, o.RPMResetAt
	}
	if o.TPM > u.TPM {
		u.TPM, u.TPMResetAt = o.TPM, o.TPMResetAt
	}
	if o.RPS > u.RPS {
		u.RPS, u.RPSResetAt = o.RPS, o.RPSResetAt
	}
	u.ActiveConcurrent = max(u.ActiveConcurrent, o.ActiveConcurrent)
}

// OrgRateLimitUsage is the JSON payload returned by
// GET /-/orgs/{org_id}/ratelimits/usage.
type OrgRateLimitUsage struct {
	OrgID     string                 `json:"org_id"`
	Enabled   bool                   `json:"enabled"`
	Backend   string                 `json:"backend"`
	Org       BucketUsage            `json:"org"`
	Teams     map[string]BucketUsage `json:"teams,omitempty"`
	Keys      map[string]BucketUsage `json:"keys,omitempty"`
	Users     map[string]BucketUsage `json:"users,omitempty"`
	Models    map[string]BucketUsage `json:"models,omitempty"`
	Providers map[string]BucketUsage `json:"providers,omitempty"`
}

// UsageSnapshot returns bounded live usage vs configured limits for orgID in
// at most three Redis round trips (two MGETs + one ZCOUNT script), never
// running KEYS or SCAN.
//
// Keys has the entries of the org's rate_limiting.keys, and one under its ID for each of
// keys (snapshots), with the limits that key is held to of its own, its organization's
// and the node's. Those hold without an enabled rate_limiting section, and so do their
// entries.
func (p *Plugin) UsageSnapshot(ctx context.Context, orgID string, keys ...*auth.APIKey) (*OrgRateLimitUsage, error) {
	backend := "memory"
	if p.isRedisHealthy() {
		backend = "redis"
	}
	snap := &OrgRateLimitUsage{
		OrgID:   orgID,
		Backend: backend,
	}

	p.mu.RLock()
	store := p.tenantStore
	p.mu.RUnlock()
	var rl *tenant.RateLimitConfig // nil without an enabled section
	if store != nil && orgID != "" {
		if orgCfg := store.Get(orgID); orgCfg != nil && orgCfg.RateLimiting != nil && orgCfg.RateLimiting.Enabled {
			rl = orgCfg.RateLimiting
			snap.Enabled = true
		}
	}

	type counterTarget struct {
		dst   *int64
		reset *time.Time
	}
	type leaseTarget struct {
		dst *int64
	}
	var queries []redisstate.CounterQuery
	var counterTargets []counterTarget
	var leaseKeys []string
	var leaseTargets []leaseTarget

	count := func(limit int, q redisstate.CounterQuery, windowSeconds int64, dst *int64, reset *time.Time) {
		if limit <= 0 {
			return
		}
		q.WindowSeconds = windowSeconds
		queries = append(queries, q)
		counterTargets = append(counterTargets, counterTarget{dst: dst, reset: reset})
	}
	enqueueCounts := func(bucket tenant.RateLimitBucket, usage *DimensionUsage, rpm, tpm redisstate.CounterQuery, rpsKey, concKey string) {
		count(bucket.RPM, rpm, redisstate.RPMWindowSeconds, &usage.RPM, &usage.RPMResetAt)
		count(bucket.TPM, tpm, redisstate.RPMWindowSeconds, &usage.TPM, &usage.TPMResetAt)
		count(bucket.RPS, redisstate.CounterQuery{Key: rpsKey}, redisstate.RPSWindowSeconds, &usage.RPS, &usage.RPSResetAt)
		if bucket.MaxConcurrent > 0 {
			leaseKeys = append(leaseKeys, concKey)
			leaseTargets = append(leaseTargets, leaseTarget{dst: &usage.ActiveConcurrent})
		}
	}
	enqueue := func(bucket tenant.RateLimitBucket, usage *DimensionUsage, rpmKey, tpmKey, rpsKey, concKey string) {
		enqueueCounts(bucket, usage, redisstate.CounterQuery{Key: rpmKey}, redisstate.CounterQuery{Key: tpmKey}, rpsKey, concKey)
	}

	snap.Org.Limits = rl.EffectiveOrgBucket()
	enqueue(
		snap.Org.Limits, &snap.Org.Usage,
		redisstate.OrgScopeKey(orgID, "rpm"),
		redisstate.OrgScopeKey(orgID, "tpm"),
		redisstate.OrgScopeKey(orgID, "rps"),
		redisstate.OrgScopeKey(orgID, "conc"),
	)

	// A limit of a model holds for more than one count (modelCounts). Its use is
	// the one of the fullest.
	type otherCount struct{ usage, of *DimensionUsage }
	var otherCounts []*otherCount

	// Collect per-entity buckets via pointers stored in a temporary slice so
	// map insertion happens after values are populated.
	type entityPending struct {
		destMap *map[string]BucketUsage
		entity  string
		bu      BucketUsage
	}
	var pending []*entityPending

	collectScope := func(scope string, entries map[string]*tenant.RateLimitBucket, destMap *map[string]BucketUsage) {
		if len(entries) == 0 {
			return
		}
		names := make([]string, 0, len(entries))
		for k := range entries {
			if k != "" {
				names = append(names, k)
			}
		}
		sort.Strings(names)
		for _, name := range names {
			resolved := rl.ResolveBucket(scope, name)
			var shared []sharedCount
			if scope == tenant.RateLimitScopeModel {
				resolved, shared = p.modelLimitCounts(rl, orgID, name)
			}
			if resolved.IsZero() {
				continue
			}
			ep := &entityPending{
				destMap: destMap,
				entity:  name,
				bu:      BucketUsage{Limits: resolved},
			}
			pending = append(pending, ep)
			enqueue(
				resolved, &ep.bu.Usage,
				redisstate.OrgEntityKey(orgID, scope, name, "rpm"),
				redisstate.OrgEntityKey(orgID, scope, name, "tpm"),
				redisstate.OrgEntityKey(orgID, scope, name, "rps"),
				redisstate.OrgEntityKey(orgID, scope, name, "conc"),
			)
			for _, c := range shared {
				o := &otherCount{usage: &DimensionUsage{}, of: &ep.bu.Usage}
				otherCounts = append(otherCounts, o)
				enqueue(
					c.limits, o.usage,
					redisstate.OrgEntityKey(orgID, c.scope, c.name, "rpm"),
					redisstate.OrgEntityKey(orgID, c.scope, c.name, "tpm"),
					redisstate.OrgEntityKey(orgID, c.scope, c.name, "rps"),
					redisstate.OrgEntityKey(orgID, c.scope, c.name, "conc"),
				)
			}
		}
	}

	if rl != nil {
		collectScope(tenant.RateLimitScopeTeam, rl.Teams, &snap.Teams)
		collectScope(tenant.RateLimitScopeKey, rl.Keys, &snap.Keys)
		collectScope(tenant.RateLimitScopeUser, rl.Users, &snap.Users)
		collectScope(tenant.RateLimitScopeModel, rl.Models, &snap.Models)
		collectScope(tenant.RateLimitScopeProvider, rl.Providers, &snap.Providers)
	}
	for _, key := range keys {
		if key == nil {
			continue
		}
		limits, name, rpm, tpm := p.keyCounts(orgID, rl, key)
		ep := &entityPending{destMap: &snap.Keys, entity: key.ID, bu: BucketUsage{Limits: limits}}
		pending = append(pending, ep)
		enqueueCounts(
			limits, &ep.bu.Usage, rpm, tpm,
			redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeKey, name, "rps"),
			redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeKey, name, "conc"),
		)
	}

	if p.usageReader != nil {
		if len(queries) > 0 {
			vals, err := p.usageReader.ReadWindows(ctx, queries)
			if err != nil {
				return nil, err
			}
			for i := range counterTargets {
				if i < len(vals) {
					*counterTargets[i].dst, *counterTargets[i].reset = vals[i].Used, vals[i].ResetAt
				}
			}
		}
		if len(leaseKeys) > 0 {
			vals, err := p.usageReader.ReadLeases(ctx, leaseKeys)
			if err != nil {
				return nil, err
			}
			for i := range leaseTargets {
				if i < len(vals) {
					*leaseTargets[i].dst = vals[i]
				}
			}
		}
	}

	for _, o := range otherCounts {
		o.of.takeFuller(*o.usage)
	}

	for _, ep := range pending {
		if *ep.destMap == nil {
			*ep.destMap = make(map[string]BucketUsage)
		}
		(*ep.destMap)[ep.entity] = ep.bu
	}
	return snap, nil
}

// sharedCount is a count of a provider and a model together, and those of the
// limits set for a name that hold for it.
type sharedCount struct {
	scope, name string
	limits      tenant.RateLimitBucket
}

// modelLimitCounts are the limits that hold for name, one of rl.Models, and the
// counts of a provider and a model together that they hold for (countsOfName): its
// own when it is a full name, else those of the providers that list it.
func (p *Plugin) modelLimitCounts(rl *tenant.RateLimitConfig, orgID, name string) (tenant.RateLimitBucket, []sharedCount) {
	defaults := rl.EffectiveDefaultBucket(tenant.RateLimitScopeModel)
	resolved := bucketOr(rl.Models[name], defaults)
	listed := func(model string) []string { return p.providersListing(orgID, model) }
	var out []sharedCount
	if id, plain, ok := strings.Cut(name, "/"); ok {
		ofFull := fullNameLimits(rl.Models, id, plain)
		if !ofAnotherProvider(listed, id, plain) {
			resolved = bucketOr(&ofFull, bucketOr(rl.Models[plain], defaults))
			return resolved, []sharedCount{{scopeProviderModel, providerModelName(id, plain), resolved}}
		}
		// Requests that send this very name to id count under it in small letters.
		out = append(out, sharedCount{tenant.RateLimitScopeModel, providerModelName(id, plain), ofFull})
	}
	for _, id := range listed(name) {
		c := sharedCount{scopeProviderModel, providerModelName(id, name), resolved}
		if slices.ContainsFunc(out, func(o sharedCount) bool { return o.name == c.name }) {
			continue
		}
		ofFull := fullNameLimits(rl.Models, id, name)
		for _, kind := range limitKinds {
			if *kind(&ofFull) > 0 {
				*kind(&c.limits) = 0
			}
		}
		out = append(out, c)
	}
	return resolved, out
}
