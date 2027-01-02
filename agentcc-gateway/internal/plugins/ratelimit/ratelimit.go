package ratelimit

import (
	"context"
	"fmt"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Plugin is a pipeline plugin that enforces request, token, RPS, and concurrency
// rate limits across org, team, key, user, model, and provider scopes, plus
// config-file key limits and the node's fair share among orgs (fairshare.go).
type Plugin struct {
	limiter     Limiter
	multi       redisstate.MultiLimiter
	conc        redisstate.ConcurrencyLimiter
	multiConc   redisstate.MultiConcurrencyLimiter
	usageReader redisstate.UsageReader
	keyStore    *auth.KeyStore
	cfg         config.RateLimitConfig
	fair        *fairShare // nil without fair_share_rpm

	// distributed is true when limiter is backed by a Redis client.
	distributed bool
	// unifiedKeyTPM is true when the caller-supplied limiter itself satisfies
	// redisstate.MultiLimiter (both *redisstate.RateLimiter and *RateLimiter).
	unifiedKeyTPM bool

	mu                sync.RWMutex
	tenantStore       *tenant.Store
	modelDB           func() *modeldb.ModelDB
	modelProviders    func(orgID, model string) []string
	metrics           *metrics.Registry
	operatorProviders map[string]tenant.RateLimitBucket

	activeLeases atomic.Int64

	// own are the in-memory limiters New made itself, which Stop stops.
	own      []*RateLimiter
	stopOnce sync.Once

	noTokenBudgetOnce sync.Once
}

// New creates a new rate limit plugin.
// If limiter is nil, an in-memory RateLimiter is created as the default.
// Stop stops only the in-memory limiters New created itself; the caller stops
// its own limiter.
func New(cfg config.RateLimitConfig, keyStore *auth.KeyStore, limiter Limiter) *Plugin {
	p := &Plugin{keyStore: keyStore, cfg: cfg}
	if limiter == nil {
		rl := NewRateLimiter()
		p.own = append(p.own, rl)
		limiter = rl
	}
	if rl, ok := limiter.(*redisstate.RateLimiter); ok && rl.Distributed() {
		p.distributed = true
	}
	multi, ok := limiter.(redisstate.MultiLimiter)
	if ok {
		p.unifiedKeyTPM = true
	} else {
		rl := NewRateLimiter()
		p.own = append(p.own, rl)
		multi = rl
	}
	conc, ok := limiter.(redisstate.ConcurrencyLimiter)
	if !ok {
		if conc, ok = multi.(redisstate.ConcurrencyLimiter); !ok {
			rl := NewRateLimiter()
			p.own = append(p.own, rl)
			conc = rl
		}
	}
	multiConc, _ := conc.(redisstate.MultiConcurrencyLimiter)
	usageReader, _ := limiter.(redisstate.UsageReader)
	if usageReader == nil {
		usageReader, _ = multi.(redisstate.UsageReader)
	}
	p.limiter, p.multi, p.conc, p.multiConc, p.usageReader = limiter, multi, conc, multiConc, usageReader
	if cfg.FairShareRPM > 0 {
		p.fair = newFairShare(int64(cfg.FairShareRPM))
	}
	return p
}

// SetTenantStore wires the live per-org tenant store so rate-limit changes
// pushed via PUT /-/orgs/{org_id}/config take effect immediately on the next
// request without gateway restart.
func (p *Plugin) SetTenantStore(store *tenant.Store) {
	p.mu.Lock()
	p.tenantStore = store
	p.mu.Unlock()
}

// SetModelDB wires the model metadata getter used for capped per-model default
// output-token estimation when requests omit max_tokens.
func (p *Plugin) SetModelDB(getter func() *modeldb.ModelDB) {
	p.mu.Lock()
	p.modelDB = getter
	p.mu.Unlock()
}

// SetModelProviders wires the lookup of the providers that list a model under
// the very name given, the organization's own and the gateway's.
func (p *Plugin) SetModelProviders(listing func(orgID, model string) []string) {
	p.mu.Lock()
	p.modelProviders = listing
	p.mu.Unlock()
}

func (p *Plugin) providersListing(orgID, model string) []string {
	p.mu.RLock()
	listing := p.modelProviders
	p.mu.RUnlock()
	if listing == nil {
		return nil
	}
	return listing(orgID, model)
}

// SetMetrics wires the Prometheus metrics registry and registers the
// rate-limit gauge collector.
func (p *Plugin) SetMetrics(reg *metrics.Registry) {
	p.mu.Lock()
	p.metrics = reg
	p.mu.Unlock()
	if reg != nil {
		reg.SetCollector("ratelimit", p.collectMetrics)
	}
}

// SetOperatorProviderLimits installs optional operator-level distributed
// provider rate limits from config.yaml providers.<id>.rate_limit.
func (p *Plugin) SetOperatorProviderLimits(provs map[string]config.ProviderConfig) {
	next := make(map[string]tenant.RateLimitBucket)
	for id, pc := range provs {
		if pc.RateLimit == nil {
			continue
		}
		b := tenant.RateLimitBucket{
			RPM:           pc.RateLimit.RPM,
			TPM:           pc.RateLimit.TPM,
			RPS:           pc.RateLimit.RPS,
			MaxConcurrent: pc.RateLimit.MaxConcurrent,
		}
		if !b.IsZero() {
			next[id] = b
		}
	}
	p.mu.Lock()
	p.operatorProviders = next
	p.mu.Unlock()
}

// IsDistributed reports whether the plugin was configured with a Redis backend.
func (p *Plugin) IsDistributed() bool {
	return p != nil && p.distributed
}

func (p *Plugin) isRedisHealthy() bool {
	if p == nil {
		return false
	}
	if rl, ok := p.limiter.(*redisstate.RateLimiter); ok {
		return rl.Available()
	}
	return false
}

// LogStartup emits the startup operational summary for rate limiting, warning
// explicitly when running with the local in-memory limiter instead of Redis.
func (p *Plugin) LogStartup() {
	if !p.cfg.Enabled {
		slog.Info("rate limiting disabled")
		return
	}
	backend := "memory"
	if p.IsDistributed() {
		backend = "redis"
	}
	p.mu.RLock()
	opProviders := len(p.operatorProviders)
	p.mu.RUnlock()
	slog.Info("rate limiting initialized",
		"enabled", true,
		"backend", backend,
		"global_rpm", p.cfg.GlobalRPM,
		"fair_share_rpm", p.cfg.FairShareRPM,
		"operator_provider_limits", opProviders,
	)
	if !p.IsDistributed() {
		slog.Warn("rate limiting running in local in-memory mode; limits are per-replica and not shared across gateway pods")
	}
}

// Stop stops the cleanup goroutines of the in-memory limiters New made
// itself; never the limiter the caller passed in. Calling it again does
// nothing.
func (p *Plugin) Stop() {
	p.stopOnce.Do(func() {
		for _, rl := range p.own {
			rl.Stop()
		}
	})
}

func (p *Plugin) Name() string { return "ratelimit" }

// Priority 38: after cache (37), before budget (40) and validation (70).
// An answer served from the cache is neither counted nor refused here.
func (p *Plugin) Priority() int { return 38 }

// ProcessRequest checks rate limits across all applicable scopes and rejects
// excess requests atomically.
func (p *Plugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) (result pipeline.PluginResult) {
	if !p.cfg.Enabled {
		return pipeline.ResultContinue()
	}

	// The node's fair share among the orgs. A request another limit below
	// refuses is taken back, so it holds no part of its org's share.
	if p.fair != nil {
		org := requestOrgID(rc)
		ok, window, resetSeconds := p.fair.admit(org, time.Now())
		if !ok {
			p.recordRejection("fair_share", dimRPM)
			err := rateLimitExceeded(limitFairShare, "fair_share", dimRPM, int64(p.cfg.FairShareRPM), 0, resetSeconds)
			stampRejectionMetadata(rc, "fair_share", dimRPM)
			return pipeline.ResultError(err)
		}
		defer func() {
			if result.Error != nil {
				p.fair.release(org, window)
			}
		}()
	}

	orgID := requestOrgID(rc)
	orgRL := p.resolveOrgConfig(rc, orgID)
	byEstimate := p.admitsByEstimate(orgID)

	// Determine key ID and the key's own limits.
	keyID := rc.Metadata["auth_key_id"]
	keyOwnRPM := 0
	keyOwnTPM := 0
	if keyID != "" && p.keyStore != nil {
		var onlyTighten bool
		keyOwnRPM, keyOwnTPM, onlyTighten = p.keyStore.OwnLimits(keyID)
		if onlyTighten && (keyOwnRPM > 0 || keyOwnTPM > 0) {
			rpm, tpm := p.limitsOfEveryKey(rc, orgRL)
			keyOwnRPM, keyOwnTPM = unlessLooser(keyOwnRPM, rpm), unlessLooser(keyOwnTPM, tpm)
		}
	}

	realKeyID := keyID
	if keyID == "" {
		keyID = "global"
	}

	// A key's own token limit acts on what its calls have used: it is read here and
	// charged when the call is done, each replica for itself, and the organization's
	// per_key_tpm holds beside it. With default_output_tokens a call has to fit in it
	// first, together with the other limits below. A limiter that callers inject and that
	// counts one thing at a time (a mock) is always asked here.
	if keyOwnTPM > 0 && !(byEstimate && p.unifiedKeyTPM) {
		if res := p.checkUsedTokens(rc, keyID, keyOwnTPM); res.Error != nil {
			return res
		}
		st := p.getOrInitState(rc)
		st.chargesKey, st.showsKey = true, true
		st.keyLeft, _ = strconv.Atoi(rc.Metadata["ratelimit_tokens_remaining"])
		if !byEstimate {
			keyOwnTPM = 0
		}
	}

	// Run unified multi-scope enforcement when the org has active limits, or
	// when unified key-own TPM needs Redis-backed reservation & settlement.
	if orgRL != nil && orgID != "" {
		return p.processMultiScope(ctx, rc, orgID, orgRL, keyID, realKeyID, int64(keyOwnRPM), int64(keyOwnTPM))
	}

	if p.unifiedKeyTPM && keyOwnTPM > 0 { // and byEstimate
		return p.processKeyOnlyLimits(ctx, rc, orgID, keyID, int64(keyOwnRPM), int64(keyOwnTPM))
	}

	// Simple per-key or gateway-global RPM path (no org limits, no key TPM).
	rpm := keyOwnRPM
	source := limitKeyOwn
	if rpm == 0 {
		if n := stampedLimit(rc, metaPerKeyRPM); n > 0 {
			rpm, source = int(n), limitPerKeyRPM
		}
	}
	if rpm == 0 {
		rpm, source = p.cfg.GlobalRPM, limitNodeRPM
	}
	if rpm == 0 {
		return pipeline.ResultContinue()
	}

	allowed, remaining, resetSeconds := p.limiter.Allow(keyID, rpm)

	// Store rate limit info in metadata for response headers.
	rc.Metadata["ratelimit_limit"] = strconv.Itoa(rpm)
	rc.Metadata["ratelimit_remaining"] = strconv.Itoa(remaining)
	rc.Metadata["ratelimit_reset"] = strconv.Itoa(resetSeconds)

	if !allowed {
		scopeHeader := "key:" + keyID
		p.recordRejection(tenant.RateLimitScopeKey, dimRPM)
		stampRejectionMetadata(rc, scopeHeader, dimRPM)
		return pipeline.ResultError(rateLimitExceeded(source, scopeHeader, dimRPM, int64(rpm), int64(remaining), resetSeconds))
	}

	return pipeline.ResultContinue()
}

// limitsOfEveryKey is what a key without limits of its own is held to, for a request.
func (p *Plugin) limitsOfEveryKey(rc *models.RequestContext, orgRL *tenant.RateLimitConfig) (rpm, tpm int) {
	if n := stampedLimit(rc, metaPerKeyRPM); orgRL == nil && n > 0 {
		return int(n), 0
	}
	return limitsOfEveryKey(orgRL, p.cfg.GlobalRPM, keyLookupKeys(rc)...)
}

// limitsOfEveryKey is what a key without limits of its own is held to: its
// organization's limits per key, else the node's requests per minute. 0 is none. names
// are the key's ID, name and prefix.
func limitsOfEveryKey(orgRL *tenant.RateLimitConfig, nodeRPM int, names ...string) (rpm, tpm int) {
	b := orgRL.ResolveBucket(tenant.RateLimitScopeKey, names...)
	if b.RPM == 0 {
		b.RPM = nodeRPM
	}
	return b.RPM, b.TPM
}

// LimitsOfKey are the requests and tokens per minute that key is held to, of its own,
// its organization's and the node's limits. 0 is none. key is a snapshot.
func LimitsOfKey(cfg config.RateLimitConfig, orgRL *tenant.RateLimitConfig, key *auth.APIKey) (rpm, tpm int) {
	if !cfg.Enabled {
		return 0, 0
	}
	rpm, tpm = key.RateLimitRPM, key.RateLimitTPM
	everyRPM, everyTPM := limitsOfEveryKey(orgRL, cfg.GlobalRPM, key.ID, key.Name, key.KeyPrefix)
	if key.LimitsOnlyTighten() {
		rpm, tpm = unlessLooser(rpm, everyRPM), unlessLooser(tpm, everyTPM)
	}
	if rpm == 0 {
		rpm = everyRPM
	}
	if tpm == 0 || !orgRL.AdmitsByEstimate() && everyTPM > 0 && everyTPM < tpm { // both hold then
		tpm = everyTPM
	}
	return rpm, tpm
}

// keyCounts are the limits that a call of key is held to, and the counters that
// ProcessRequest holds its requests and its tokens in: which ones depends on what its
// organization has set. orgRL is the organization's enabled section or nil, name what
// the key counts under there. key is a snapshot.
func (p *Plugin) keyCounts(orgID string, orgRL *tenant.RateLimitConfig, key *auth.APIKey) (limits tenant.RateLimitBucket, name string, rpm, tpm redisstate.CounterQuery) {
	name = key.ID
	if !p.cfg.Enabled {
		return limits, name, rpm, tpm
	}
	names := []string{key.ID, key.Name, key.KeyPrefix}
	limits = orgRL.ResolveBucket(tenant.RateLimitScopeKey, names...)
	limits.RPM, limits.TPM = LimitsOfKey(p.cfg, orgRL, key)

	ownTPM := key.RateLimitTPM
	if key.LimitsOnlyTighten() {
		_, every := limitsOfEveryKey(orgRL, p.cfg.GlobalRPM, names...)
		ownTPM = unlessLooser(ownTPM, every)
	}
	multiScope := orgID != "" && orgRL.HasAnyLimits() // processMultiScope
	fitsFirst := p.unifiedKeyTPM && orgRL.AdmitsByEstimate()
	if multiScope {
		name = keyCountName(orgRL, key.ID, names...)
	}

	rpm = redisstate.CounterQuery{Key: redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeKey, name, "rpm")}
	if !multiScope && !(fitsFirst && ownTPM > 0) {
		rpm = redisstate.CounterQuery{Key: key.ID, AdmitLimit: int64(limits.RPM)}
	}
	tpm = redisstate.CounterQuery{Key: redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeKey, name, "tpm")}
	if !fitsFirst && ownTPM > 0 && ownTPM == limits.TPM {
		tpm = redisstate.CounterQuery{Key: tokenWindowKey(key.ID), PerReplica: true}
	}
	return limits, name, rpm, tpm
}

// keyCountName is what a key counts under in an organization with limits: the first of
// names that has an entry in rate_limiting.keys, else its ID.
func keyCountName(orgRL *tenant.RateLimitConfig, keyID string, names ...string) string {
	for _, name := range names {
		if _, ok := orgRL.Keys[name]; ok && name != "" {
			return name
		}
	}
	return keyID
}

// unlessLooser is own, or 0 when every is a tighter limit.
func unlessLooser(own, every int) int {
	if every > 0 && every < own {
		return 0
	}
	return own
}

// tokenWindowKey is the count of a key's own tokens, apart from that of its requests.
func tokenWindowKey(keyID string) string { return "{key:" + redisstate.KeyPart(keyID) + "}:tpm" }

// tokenLimit is the key's own token-per-minute limit (rate_limit_tpm), 0 when
// it has none.
func (p *Plugin) tokenLimit(keyID string) int {
	if keyID == "" || p.keyStore == nil {
		return 0
	}
	_, tpm, _ := p.keyStore.OwnLimits(keyID)
	return tpm
}

// admitsByEstimate reports whether the organization has chosen that a call has to fit under
// a token limit before it goes out (tenant.RateLimitConfig.AdmitsByEstimate).
func (p *Plugin) admitsByEstimate(orgID string) bool {
	p.mu.RLock()
	store := p.tenantStore
	p.mu.RUnlock()
	if store == nil || orgID == "" {
		return false
	}
	org := store.Get(orgID)
	return org != nil && org.RateLimiting.AdmitsByEstimate()
}

// checkUsedTokens refuses a call of a key whose own tokens of the minute are used up. What
// this call uses is charged when it is done (chargeKeyTokens), so one call can pass the
// limit before the next is refused.
func (p *Plugin) checkUsedTokens(rc *models.RequestContext, keyID string, tpm int) pipeline.PluginResult {
	limiter, ok := p.limiter.(TokenLimiter)
	if !ok {
		p.warnNoTokenBudget()
		return pipeline.ResultContinue()
	}

	allowed, remaining, resetSeconds := limiter.AllowTokens(tokenWindowKey(keyID), tpm)
	rc.Metadata["ratelimit_tokens_limit"] = strconv.Itoa(tpm)
	rc.Metadata["ratelimit_tokens_remaining"] = strconv.Itoa(remaining)
	rc.SetResponseHeader("x-ratelimit-limit-tokens", strconv.Itoa(tpm))
	rc.SetResponseHeader("x-ratelimit-remaining-tokens", strconv.Itoa(remaining))
	rc.SetResponseHeader("x-ratelimit-reset-tokens", strconv.Itoa(resetSeconds))

	if !allowed {
		scopeHeader := "key:" + keyID
		p.recordRejection(tenant.RateLimitScopeKey, dimTPM)
		stampRejectionMetadata(rc, scopeHeader, dimTPM)
		return pipeline.ResultError(keyTokenLimitExceeded(scopeHeader, int64(tpm), int64(remaining), resetSeconds))
	}
	return pipeline.ResultContinue()
}

func (p *Plugin) warnNoTokenBudget() {
	p.noTokenBudgetOnce.Do(func() {
		slog.Warn("a token rate limit is configured but the active limiter cannot hold one; it is not enforced",
			"limiter", fmt.Sprintf("%T", p.limiter))
	})
}

// ProcessResponse settles token reservations to actual usage and releases all
// in-flight concurrency leases (both request-level and provider-level).
func (p *Plugin) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.finalizeRequest(rc)
	if st, ok := rc.RateLimitState.(*requestState); ok && st != nil && st.chargesKey {
		used := p.chargeKeyTokens(rc)
		if st.showsKey && used > 0 {
			left := strconv.Itoa(max(st.keyLeft-used, 0))
			rc.Metadata["ratelimit_tokens_remaining"] = left
			rc.SetResponseHeader("x-ratelimit-remaining-tokens", left)
		}
	}
	return pipeline.ResultContinue()
}

// chargeKeyTokens adds the tokens of an answered call to its key's own minute, and returns
// them.
func (p *Plugin) chargeKeyTokens(rc *models.RequestContext) (used int) {
	if !p.cfg.Enabled || rc.Flags.CacheHit || unmeasuredCompletion(rc) {
		return 0
	}
	keyID := rc.Metadata["auth_key_id"]
	if keyID == "" {
		keyID = "global"
	}
	if p.tokenLimit(keyID) == 0 {
		return 0
	}
	limiter, ok := p.limiter.(TokenLimiter)
	if !ok {
		return 0
	}
	used = tokensUsed(rc)
	limiter.AddTokens(tokenWindowKey(keyID), used)
	return used
}

// keyTokenLimitExceeded builds the 429 APIError for a config-file key's own
// rate_limit_tpm ceiling, preserving code "token_rate_limit_exceeded".
func keyTokenLimitExceeded(scopeHeader string, limit, remaining int64, resetSeconds int) *models.APIError {
	field := "rate_limit_tpm"
	return (&models.APIError{
		Status:  http.StatusTooManyRequests,
		Type:    "rate_limit_error",
		Code:    "token_rate_limit_exceeded",
		Message: fmt.Sprintf("Token rate limit exceeded (%s = %d, scope = %s). Please retry after %d seconds.", field, limit, scopeHeader, resetSeconds),
		Param:   &field,
		Metadata: map[string]any{
			"scope":         scopeHeader,
			"dimension":     dimTPM,
			"limit":         limit,
			"retry_after_s": resetSeconds,
		},
		RetryAfterSec: resetSeconds,
		RetryAfter:    strconv.Itoa(resetSeconds),
		Headers: map[string]string{
			"x-agentcc-ratelimit-scope":    scopeHeader,
			"x-ratelimit-limit-tokens":     strconv.FormatInt(limit, 10),
			"x-ratelimit-remaining-tokens": strconv.FormatInt(remaining, 10),
			"x-ratelimit-reset-tokens":     strconv.Itoa(resetSeconds),
		},
	}).MarkLimitRefusal()
}

// rateLimitExceeded is the 429 for a request any scope or dimension refused.
// It preserves code "rate_limit_exceeded", names the limit field and scope in
// both message and structured metadata, and attaches Retry-After plus
// x-agentcc-ratelimit-scope and dimension headers for every API dialect.
func rateLimitExceeded(l limitName, scopeHeader, dimension string, limit, remaining int64, resetSeconds int) *models.APIError {
	if resetSeconds < 1 {
		resetSeconds = 1
	}
	if remaining < 0 {
		remaining = 0
	}
	field := l.field
	headers := map[string]string{
		"x-agentcc-ratelimit-scope": scopeHeader,
	}
	switch dimension {
	case dimRPM:
		headers["x-ratelimit-limit-requests"] = strconv.FormatInt(limit, 10)
		headers["x-ratelimit-remaining-requests"] = strconv.FormatInt(remaining, 10)
		headers["x-ratelimit-reset-requests"] = strconv.Itoa(resetSeconds)
	case dimTPM:
		headers["x-ratelimit-limit-tokens"] = strconv.FormatInt(limit, 10)
		headers["x-ratelimit-remaining-tokens"] = strconv.FormatInt(remaining, 10)
		headers["x-ratelimit-reset-tokens"] = strconv.Itoa(resetSeconds)
	case dimRPS:
		headers["x-ratelimit-limit-rps"] = strconv.FormatInt(limit, 10)
		headers["x-ratelimit-remaining-rps"] = strconv.FormatInt(remaining, 10)
		headers["x-ratelimit-reset-rps"] = strconv.Itoa(resetSeconds)
	case dimConcurrency:
		headers["x-ratelimit-limit-concurrency"] = strconv.FormatInt(limit, 10)
		headers["x-ratelimit-remaining-concurrency"] = strconv.FormatInt(remaining, 10)
	}
	code := "rate_limit_exceeded"
	if dimension == dimConcurrency && l != limitPerKeyParallel {
		code = "concurrency_limit_exceeded"
	}
	return (&models.APIError{
		Status: http.StatusTooManyRequests,
		Type:   "rate_limit_error",
		Code:   code,
		Message: fmt.Sprintf("Rate limit exceeded: %s (%s = %d). Please retry after %d seconds.",
			l.what, l.field, limit, resetSeconds),
		Param: &field,
		Metadata: map[string]any{
			"scope":         metadataScope(scopeHeader),
			"dimension":     dimension,
			"limit":         limit,
			"retry_after_s": resetSeconds,
		},
		RetryAfterSec: resetSeconds,
		RetryAfter:    strconv.Itoa(resetSeconds),
		Headers:       headers,
	}).MarkLimitRefusal()
}

// oversizedTokenLimitExceeded builds a non-retryable 429 when a single
// request's estimated token count alone exceeds the configured TPM limit.
// RetryAfterSec and RetryAfter are intentionally omitted so callers do not
// spin retrying a request that can never fit without shrinking input/max_tokens.
func oversizedTokenLimitExceeded(l limitName, scopeHeader string, limit, estimate int64, isKeyOwnTPM bool) *models.APIError {
	field := l.field
	code := "rate_limit_exceeded"
	if isKeyOwnTPM {
		code = "token_rate_limit_exceeded"
	}
	return (&models.APIError{
		Status: http.StatusTooManyRequests,
		Type:   "rate_limit_error",
		Code:   code,
		Message: fmt.Sprintf("Request estimated tokens (%d) exceed the configured TPM limit (%s = %d); reduce prompt size or max_tokens.",
			estimate, l.field, limit),
		Param: &field,
		Metadata: map[string]any{
			"scope":            metadataScope(scopeHeader),
			"dimension":        dimTPM,
			"limit":            limit,
			"estimated_tokens": estimate,
			"retryable":        false,
		},
		Headers: map[string]string{
			"x-agentcc-ratelimit-scope":    scopeHeader,
			"x-ratelimit-limit-tokens":     strconv.FormatInt(limit, 10),
			"x-ratelimit-remaining-tokens": "0",
		},
	}).MarkLimitRefusal()
}

// metadataScope returns the scope value serialized into the 429 JSON error
// metadata. Model-scope refusals emit "model" (never a model ID or ARN) so
// error bodies never disclose routed target ARNs, while the
// x-agentcc-ratelimit-scope header retains the requested model name.
func metadataScope(scopeHeader string) string {
	if strings.HasPrefix(scopeHeader, "model:") {
		return tenant.RateLimitScopeModel
	}
	return scopeHeader
}

func stampRejectionMetadata(rc *models.RequestContext, scopeHeader, dimension string) {
	if rc == nil || rc.Metadata == nil {
		return
	}
	rc.Metadata["ratelimit_scope"] = scopeHeader
	rc.Metadata["ratelimit_dimension"] = dimension
}

// answerUsage is the usage of the request's chat answer: the served answer's,
// or that of an answer a post-stage check withheld (rc.WithheldUsage), which
// the provider gave and counted all the same.
func answerUsage(rc *models.RequestContext) *models.Usage {
	return rc.UsageForAccounting()
}

// tokensUsed reports what the answered request cost, from whichever response
// the endpoint produced. An endpoint that reports no tokens charges nothing.
func tokensUsed(rc *models.RequestContext) int {
	u := answerUsage(rc)
	switch {
	case u != nil:
		if total := u.TotalTokens; total > 0 {
			return total
		}
		return u.PromptTokens + u.CompletionTokens
	case rc.EmbeddingResponse != nil && rc.EmbeddingResponse.Usage != nil:
		if total := rc.EmbeddingResponse.Usage.TotalTokens; total > 0 {
			return total
		}
		return rc.EmbeddingResponse.Usage.PromptTokens
	default:
		return 0
	}
}
