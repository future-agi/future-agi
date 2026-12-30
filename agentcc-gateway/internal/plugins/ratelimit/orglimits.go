package ratelimit

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/tokenizer"
)

// Legacy stamped metadata keys kept for backward compatibility with callers and
// isolated plugin unit tests that construct RequestContexts without a tenant
// store. When tenantStore is wired, live org configs are read directly.
const (
	metaOrgRPM            = "org_rate_limit_rpm"
	metaOrgTPM            = "org_rate_limit_tpm"
	metaPerKeyRPM         = "org_rate_limit_per_key_rpm"
	metaPerKeyTPM         = "org_rate_limit_per_key_tpm"
	metaPerUserRPM        = "org_rate_limit_per_user_rpm"
	metaPerModelRPM       = "org_rate_limit_per_model_rpm"
	metaPerKeyMaxParallel = "org_rate_limit_per_key_max_parallel"

	// Dimension identifiers used across metrics, error metadata, and headers.
	dimRPM         = "rpm"
	dimTPM         = "tpm"
	dimRPS         = "rps"
	dimConcurrency = "concurrency"

	// maxLeaseKeepaliveDuration caps any lease keepalive goroutine so even a
	// hypothetical missed finalizer can never leak a lease or goroutine forever.
	maxLeaseKeepaliveDuration = time.Hour
)

// limitName is a limit as a refusal names it: the field that set it and what
// it counts.
type limitName struct{ field, what string }

var (
	limitKeyOwn         = limitName{"rate_limit_rpm", "this API key's own requests per minute"}
	limitKeyOwnTPM      = limitName{"rate_limit_tpm", "this API key's own tokens per minute"}
	limitPerKeyRPM      = limitName{"per_key_rpm", "requests per minute for each API key of this organization"}
	limitNodeRPM        = limitName{"rate_limiting.global_rpm", "requests per minute for each API key on this gateway"}
	limitOrgRPM         = limitName{"global_rpm", "this organization's requests per minute, all keys together"}
	limitOrgTPM         = limitName{"global_tpm", "this organization's tokens per minute, all keys together"}
	limitOrgRPS         = limitName{"global_rps", "this organization's requests per second, all keys together"}
	limitOrgConcurrent  = limitName{"global_max_concurrent", "this organization's in-flight requests"}
	limitTeamRPM        = limitName{"team_rpm", "requests per minute for this team"}
	limitTeamTPM        = limitName{"team_tpm", "tokens per minute for this team"}
	limitTeamRPS        = limitName{"team_rps", "requests per second for this team"}
	limitTeamConcurrent = limitName{"team_max_concurrent", "in-flight requests for this team"}
	limitPerKeyTPM      = limitName{"per_key_tpm", "tokens per minute for each API key of this organization"}
	limitKeyRPS         = limitName{"key_rps", "requests per second for this API key"}
	limitPerKeyParallel = limitName{"per_key_max_parallel", "in-flight requests for each API key of this organization"}
	limitPerUser        = limitName{"per_user_rpm", "requests per minute for each user in this organization"}
	limitUserTPM        = limitName{"user_tpm", "tokens per minute for each user in this organization"}
	limitUserRPS        = limitName{"user_rps", "requests per second for each user in this organization"}
	limitUserConcurrent = limitName{"user_max_concurrent", "in-flight requests for each user in this organization"}
	limitPerModel       = limitName{"per_model_rpm", "requests per minute for each model in this organization"}
	limitModelTPM       = limitName{"model_tpm", "tokens per minute for each model in this organization"}
	limitModelRPS       = limitName{"model_rps", "requests per second for each model in this organization"}
	limitModelConc      = limitName{"model_max_concurrent", "in-flight requests for each model in this organization"}
	limitProviderRPM    = limitName{"provider_rpm", "requests per minute for this provider"}
	limitProviderTPM    = limitName{"provider_tpm", "tokens per minute for this provider"}
	limitProviderRPS    = limitName{"provider_rps", "requests per second for this provider"}
	limitProviderConc   = limitName{"provider_max_concurrent", "in-flight requests for this provider"}
)

type checkMeta struct {
	name         limitName
	scopeKind    string
	scopeHeader  string
	dimension    string
	isKeyOwnTPM  bool
	keyTokenMeta bool // also mirror into ratelimit_tokens_limit/remaining metadata
}

type leaseMeta struct {
	name        limitName
	scopeKind   string
	scopeHeader string
}

// requestState holds active request-scoped and provider-scoped rate-limit holds
// on rc.RateLimitState so both ProcessResponse and rc.AddFinalizer can settle
// and release cleanly, once.
type requestState struct {
	mu                        sync.Mutex
	requestHold               *requestHold
	providerHold              *ProviderHold
	providerRejectionRecorded bool
	chargesKey                bool // the key's own token limit counts what the call uses
	keyLeft                   int  // what was left of it before
	showsKey                  bool // and is in the headers: no other token limit holds
}

type requestHold struct {
	plugin          *Plugin
	tpmKeys         []string
	estimate        int64
	byEstimate      bool // the call had to fit first (tenant.RateLimitConfig.AdmitsByEstimate)
	decision        redisstate.LimitDecision
	remaining       int64 // after estimate: below 0 when that is more than was left
	setKeyTokenMeta bool

	leaseKeys     []string
	leaseID       string
	leaseLocal    bool
	stopKeepalive func()

	once sync.Once
}

func (p *Plugin) getOrInitState(rc *models.RequestContext) *requestState {
	if rc == nil {
		return nil
	}
	if st, ok := rc.RateLimitState.(*requestState); ok && st != nil {
		return st
	}
	st := &requestState{}
	rc.RateLimitState = st
	rc.AddFinalizer(func() {
		p.finalizeState(rc, st, false)
	})
	return st
}

func (p *Plugin) finalizeRequest(rc *models.RequestContext) {
	if rc == nil {
		return
	}
	st, ok := rc.RateLimitState.(*requestState)
	if !ok || st == nil {
		return
	}
	p.finalizeState(rc, st, true)
}

func (p *Plugin) finalizeState(rc *models.RequestContext, st *requestState, fromPostPlugin bool) {
	if st == nil {
		return
	}
	st.mu.Lock()
	rh := st.requestHold
	ph := st.providerHold
	st.mu.Unlock()
	if rh != nil {
		rh.finalize(rc, fromPostPlugin)
	}
	if ph != nil {
		ph.settle(rc, fromPostPlugin)
	}
}

func (h *requestHold) finalize(rc *models.RequestContext, fromPostPlugin bool) {
	h.once.Do(func() {
		if h.stopKeepalive != nil {
			h.stopKeepalive()
		}
		if len(h.leaseKeys) > 0 {
			h.plugin.releaseLeases(h.leaseKeys, h.leaseID, h.leaseLocal)
			h.plugin.activeLeases.Add(-int64(len(h.leaseKeys)))
		}
		if len(h.tpmKeys) == 0 {
			return
		}
		if rc != nil && rc.Flags.CacheHit {
			return
		}
		delta := int64(0)
		if !h.byEstimate && unmeasuredCompletion(rc) {
			delta = 0
		} else if used, known := usedTokens(rc); known {
			delta = used - h.estimate
		} else if shouldRefundEstimate(rc, fromPostPlugin) {
			delta = -h.estimate
		}
		if delta != 0 {
			h.plugin.multi.Settle(h.tpmKeys, h.decision, delta)
		}
		if rc != nil {
			remaining := h.remaining - delta
			if remaining < 0 {
				remaining = 0
			}
			remStr := strconv.FormatInt(remaining, 10)
			rc.SetResponseHeader("x-ratelimit-remaining-tokens", remStr)
			if h.setKeyTokenMeta && rc.Metadata != nil {
				rc.Metadata["ratelimit_tokens_remaining"] = remStr
			}
		}
	})
}

// unmeasuredCompletion reports whether a stream of /v1/completions ended without any usage of
// its provider, as one of OpenAI does when its client leaves: its count is an estimate of
// what came until then. v1.68 had none there. What such a stream held stays counted, unless
// each call has to fit first. One whose provider reported a part settles on its usage:
// Anthropic reports the prompt at the start.
func unmeasuredCompletion(rc *models.RequestContext) bool {
	return rc != nil && rc.EndpointType == "completion" && rc.IsStream && rc.Flags.NoUsageReported
}

// shouldRefundEstimate reports whether a pre-request TPM reservation with no
// recorded actual usage should be refunded. Any counted request without an
// upstream response refunds unless it completed cleanly on the non-response
// native pass-through endpoint that uses tokens (genai_embed) with no errors
// or timeout. A token count reserves nothing (estimateTokens).
func shouldRefundEstimate(rc *models.RequestContext, fromPostPlugin bool) bool {
	if rc == nil {
		return true
	}
	if rc.Response != nil || rc.EmbeddingResponse != nil || rc.ProviderUsage != nil || rc.WithheldUsage != nil {
		return false
	}
	if !fromPostPlugin || len(rc.Errors) > 0 || rc.Flags.Timeout {
		return true
	}
	switch rc.EndpointType {
	case "genai_embed":
		if rc.Metadata != nil {
			if code, err := strconv.Atoi(rc.Metadata[models.ResponseStatusMetadataKey]); err == nil && code >= 400 {
				return true
			}
		}
		return false
	default:
		return true
	}
}

func (p *Plugin) releaseLeases(keys []string, id string, local bool) {
	if len(keys) == 0 || id == "" {
		return
	}
	if p.multiConc != nil {
		p.multiConc.ReleaseN(keys, id, local)
		return
	}
	for _, k := range keys {
		p.conc.Release(k, id, local)
	}
}

func (p *Plugin) acquireLeases(checks []redisstate.LeaseCheck, id string) redisstate.LeaseDecision {
	if len(checks) == 0 {
		return redisstate.LeaseDecision{Allowed: true, Refused: -1}
	}
	if p.multiConc != nil {
		d := p.multiConc.AcquireN(checks, id, redisstate.DefaultLeaseTTL)
		if d.Local {
			p.recordRedisFallback("lease")
		}
		return d
	}
	// Fallback when a custom ConcurrencyLimiter does not implement MultiConcurrencyLimiter.
	acquired := make([]string, 0, len(checks))
	var anyLocal bool
	for i := range checks {
		ok, local := p.conc.Acquire(checks[i].Key, id, checks[i].Limit, redisstate.DefaultLeaseTTL)
		anyLocal = anyLocal || local
		if !ok {
			for _, k := range acquired {
				p.conc.Release(k, id, anyLocal)
			}
			checks[i].Active = checks[i].Limit
			checks[i].Remaining = 0
			return redisstate.LeaseDecision{Refused: i, Local: anyLocal}
		}
		checks[i].Active = 1
		checks[i].Remaining = checks[i].Limit - 1
		if checks[i].Remaining < 0 {
			checks[i].Remaining = 0
		}
		acquired = append(acquired, checks[i].Key)
	}
	return redisstate.LeaseDecision{Allowed: true, Refused: -1, Local: anyLocal}
}

// isCountedEndpoint reports whether an endpoint participates in org-level rate
// limiting (chat, completions, responses, anthropic messages/count_tokens,
// gemini /v1beta, embeddings, speech/transcription relay, decision, video).
// Non-token media/management routes (images, audio TTS/STT, OCR, rerank, search,
// files) stay uncounted unless explicitly stamped.
func isCountedEndpoint(rc *models.RequestContext) bool {
	if rc == nil {
		return false
	}
	switch rc.EndpointType {
	case "", "chat", "completion", "responses",
		"anthropic_messages", "anthropic_count_tokens",
		"genai_generate", "genai_stream", "genai_count_tokens", "genai_embed",
		"embedding",
		"speech_relay", "transcription_relay",
		"decision", "video":
		return true
	default:
		return false
	}
}

// resolveOrgConfig returns the active RateLimitConfig for orgID, reading live from
// tenantStore when wired and falling back to legacy handler-stamped metadata for
// isolated unit tests. On an endpoint that the section does not count, or not with
// all of its limits, it is the config without them and not nil: the limits of a key
// itself then count there where they do on the others.
func (p *Plugin) resolveOrgConfig(rc *models.RequestContext, orgID string) *tenant.RateLimitConfig {
	if orgID == "" {
		return nil
	}
	p.mu.RLock()
	store := p.tenantStore
	p.mu.RUnlock()

	if store != nil {
		if orgCfg := store.Get(orgID); orgCfg != nil && orgCfg.RateLimiting != nil && orgCfg.RateLimiting.Enabled {
			rl := orgCfg.RateLimiting
			switch {
			case !rl.HasAnyLimits():
				return nil
			case !isCountedEndpoint(rc):
				return rl.ForRoutesNotCounted()
			case rc.EndpointType == "embedding":
				return rl.ForEmbeddings()
			}
			return rl
		}
		// When tenantStore is present and has an explicit entry without enabled
		// limits, still honor handler-stamped metadata only if no tenant entry
		// existed (e.g. mixed unit tests).
		if store.Get(orgID) != nil || !isCountedEndpoint(rc) {
			return nil
		}
	}

	if !hasOrgLimits(rc) {
		return nil
	}
	return rateLimitConfigFromMetadata(rc)
}

func rateLimitConfigFromMetadata(rc *models.RequestContext) *tenant.RateLimitConfig {
	rl := &tenant.RateLimitConfig{
		Enabled:           true,
		GlobalRPM:         int(stampedLimit(rc, metaOrgRPM)),
		GlobalTPM:         int(stampedLimit(rc, metaOrgTPM)),
		PerKeyRPM:         int(stampedLimit(rc, metaPerKeyRPM)),
		PerKeyTPM:         int(stampedLimit(rc, metaPerKeyTPM)),
		PerUserRPM:        int(stampedLimit(rc, metaPerUserRPM)),
		PerKeyMaxParallel: int(stampedLimit(rc, metaPerKeyMaxParallel)),
	}
	if v := rc.Metadata[metaPerModelRPM]; v != "" && !callerSupplied(rc, metaPerModelRPM) {
		var m map[string]int64
		if json.Unmarshal([]byte(v), &m) == nil && len(m) > 0 {
			if len(m) == 1 {
				for _, rpm := range m {
					if rpm > 0 {
						rl.PerModelRPM = int(rpm)
					}
				}
			}
			modelsMap := make(map[string]*tenant.RateLimitBucket, len(m))
			for name, rpm := range m {
				if rpm > 0 {
					modelsMap[name] = &tenant.RateLimitBucket{RPM: int(rpm)}
				}
			}
			if len(modelsMap) > 0 {
				rl.Models = modelsMap
			}
		}
	}
	return rl
}

// hasOrgLimits reports whether the handler stamped any of the org's own
// limits. It only reads the map, so an org without limits pays no allocation.
func hasOrgLimits(rc *models.RequestContext) bool {
	return rc.Metadata[metaOrgRPM] != "" || rc.Metadata[metaOrgTPM] != "" ||
		rc.Metadata[metaPerKeyTPM] != "" || rc.Metadata[metaPerUserRPM] != "" ||
		rc.Metadata[metaPerModelRPM] != "" || rc.Metadata[metaPerKeyMaxParallel] != ""
}

// stampedLimit is the positive limit under key, or 0. A value the caller sent
// in its own metadata (CustomMetadataKeys) is never a limit.
func stampedLimit(rc *models.RequestContext, key string) int64 {
	v := rc.Metadata[key]
	if v == "" || callerSupplied(rc, key) {
		return 0
	}
	n, err := strconv.ParseInt(v, 10, 64)
	if err != nil || n <= 0 {
		return 0
	}
	return n
}

func callerSupplied(rc *models.RequestContext, key string) bool {
	return slices.Contains(rc.CustomMetadataKeys, key)
}

// requestOrgID is the org the handler resolved the request to.
func requestOrgID(rc *models.RequestContext) string {
	if org := rc.Metadata["org_id"]; org != "" {
		return org
	}
	return rc.Metadata["key_org_id"]
}

// requestTeamID reuses the exact team identity model used by Budgets
// (auth plugin's key_team, else rbac_team).
func requestTeamID(rc *models.RequestContext) string {
	if team := rc.Metadata["key_team"]; team != "" {
		return team
	}
	return rc.Metadata["rbac_team"]
}

// keyLookupKeys returns the candidate keys checked against rate_limiting.keys,
// matching the Budgets key identity order (id, name, prefix).
func keyLookupKeys(rc *models.RequestContext) []string {
	var out [3]string
	n := 0
	for _, k := range []string{
		rc.Metadata["auth_key_id"],
		rc.Metadata["auth_key_name"],
		rc.Metadata["auth_key_prefix"],
	} {
		if k != "" {
			out[n] = k
			n++
		}
	}
	return out[:n]
}

// requestUserID resolves the explicit user ID for rate limiting (explicit-user):
// agent context UserID (x-agentcc-user-id / metadata.agent.user_id), which chat
// completions have, else the body's user (rc.UserID). byHeader also reads the
// x-agentcc-user-id / x-agentcc-user request header, before the body's user, so
// that Anthropic Messages, Gemini /v1beta, Completions, and Responses support it
// uniformly; per_user_rpm alone never did. Never falls back to implicit
// auth_key_owner unless the body explicitly named it.
func requestUserID(rc *models.RequestContext, byHeader bool) string {
	if rc.Agent.UserID != "" {
		return rc.Agent.UserID
	}
	if byHeader && rc.RequestHeaders != nil {
		if v := strings.TrimSpace(rc.RequestHeaders.Get("x-agentcc-user-id")); v != "" {
			return v
		}
		if v := strings.TrimSpace(rc.RequestHeaders.Get("x-agentcc-user")); v != "" {
			return v
		}
	}
	if rc.EmbeddingRequest != nil {
		return rc.EmbeddingRequest.User // rc.UserID is the key's owner there
	}
	u := rc.UserID
	if u != "" && u == rc.Metadata["auth_key_owner"] && !bodyNamesUser(rc, u) {
		return ""
	}
	return u
}

// bodyNamesUser reports whether the request body's own user field is u.
func bodyNamesUser(rc *models.RequestContext, u string) bool {
	return rc.Request != nil && rc.Request.User == u
}

// requestModels returns the model names counted for this request: the requested
// model (or the single stamped legacy model name) plus rc.RoutedModel when a
// routing override renamed it, so aliases cannot bypass model limits.
func requestModels(rc *models.RequestContext) ([2]string, int) {
	var out [2]string
	n := 0
	primary := rc.Model
	if primary == "" {
		if v := rc.Metadata[metaPerModelRPM]; v != "" && !callerSupplied(rc, metaPerModelRPM) {
			var m map[string]int64
			if json.Unmarshal([]byte(v), &m) == nil && len(m) == 1 {
				for model := range m {
					primary = model
				}
			}
		}
	}
	if primary != "" {
		out[n] = primary
		n++
	}
	if routed := rc.RoutedModel; routed != "" && routed != primary {
		out[n] = routed
		n++
	}
	return out, n
}

// modelsNamed are the names that per_model_rpm alone counts, each with a count of its own:
// the one that the request sent, which the handler stamped before an alias of the
// organization changed it, and the one that a routing override put in its place.
func modelsNamed(rc *models.RequestContext) []string {
	sent := rc.Model
	if v := rc.Metadata[metaPerModelRPM]; v != "" && !callerSupplied(rc, metaPerModelRPM) {
		var stamped map[string]int64
		if json.Unmarshal([]byte(v), &stamped) == nil && len(stamped) == 1 && stamped[sent] == 0 {
			for name := range stamped {
				sent = name
			}
		}
	}
	if sent == "" {
		return nil
	}
	if routed := rc.RoutedModel; routed != "" && routed != rc.Model && routed != sent {
		return []string{sent, routed}
	}
	return []string{sent}
}

// scopeProviderModel is the scope of the counts of a provider and a model
// together. They are apart from those of the names that requests send: the name
// "openai/gpt-4o" can also be a model of OpenRouter.
const scopeProviderModel = "provider_model"

// modelCount is one count that a request takes a place in, and its limits.
type modelCount struct {
	scope, name string
	limits      tenant.RateLimitBucket
}

// limitKinds are the limits of a bucket. Each is looked up by itself: an entry that
// sets one of them does not hide the others from the next entry.
var limitKinds = []func(*tenant.RateLimitBucket) *int{
	func(b *tenant.RateLimitBucket) *int { return &b.RPM },
	func(b *tenant.RateLimitBucket) *int { return &b.TPM },
	func(b *tenant.RateLimitBucket) *int { return &b.RPS },
	func(b *tenant.RateLimitBucket) *int { return &b.MaxConcurrent },
}

// modelCounts are the counts of a request for the model sent. variant is the
// ending that routing cut off the name (gpt-4o:floor), "" for a name it kept
// whole. The name without it counts, but a limit that is set for the name with
// the ending holds instead, with a count of its own. listed gives the providers
// that list a model under the very name given.
func modelCounts(rl *tenant.RateLimitConfig, sent, providerID, variant string, listed func(model string) []string) []modelCount {
	defaults := rl.EffectiveDefaultBucket(tenant.RateLimitScopeModel)
	whole, cut := strings.CutSuffix(sent, ":"+variant)
	if variant == "" || !cut {
		return countsOfName(rl, sent, providerID, defaults, listed)
	}
	out := countsOfName(rl, sent, providerID, tenant.RateLimitBucket{}, listed)
	withEnding := len(out)
	for _, c := range countsOfName(rl, whole, providerID, defaults, listed) {
		for _, kind := range limitKinds {
			if slices.ContainsFunc(out[:withEnding], func(o modelCount) bool { return *kind(&o.limits) > 0 }) {
				*kind(&c.limits) = 0
			}
		}
		out = append(out, c)
	}
	return out
}

// countsOfName are the counts of a request that names its model sent. The provider
// and the model together have one, however the request names the model: gpt-4o and
// openai/gpt-4o, sent to providerID "openai", share it, and azure/gpt-4o has its
// own. A name sent without the provider also has the count of that name, whichever
// provider serves it. Only providerID, the provider the request is routed to, is
// read as a prefix: deepseek/deepseek-r1 on OpenRouter is a name without its
// provider.
//
// The limit of the shared count is the one set for the full name, else the one of
// the plain name, else the default. A name that has a limit of its own keeps it:
// where both have one, requests with the plain name have theirs and a count apart.
func countsOfName(rl *tenant.RateLimitConfig, sent, providerID string, defaults tenant.RateLimitBucket, listed func(model string) []string) []modelCount {
	plain := sent
	if id, rest, ok := strings.Cut(sent, "/"); ok && rest != "" && strings.EqualFold(id, providerID) {
		plain = rest
	}
	bare := plain == sent
	ofPlain := bucketOr(rl.Models[plain], tenant.RateLimitBucket{})
	if providerID == "" {
		return []modelCount{{tenant.RateLimitScopeModel, plain, bucketOr(&ofPlain, defaults)}}
	}
	full := providerModelName(providerID, plain)
	ofFull := fullNameLimits(rl.Models, providerID, plain)
	shared := modelCount{scopeProviderModel, full, ofFull}
	byName := modelCount{scope: tenant.RateLimitScopeModel, name: plain, limits: ofPlain}
	if !bare {
		byName = modelCount{scope: tenant.RateLimitScopeModel, name: full}
	}
	if !ofFull.IsZero() && ofAnotherProvider(listed, providerID, plain) {
		// The limit is that of the other provider's model. It holds for the
		// requests that send this very name.
		shared.limits = tenant.RateLimitBucket{}
		if !bare {
			byName.limits = ofFull
		}
	}
	for _, kind := range limitKinds {
		s, n, general := kind(&shared.limits), kind(&byName.limits), *kind(&defaults)
		switch {
		case *n > 0 && (*s > 0 || !bare): // the name has its own limit
			*s = 0
		case *s > 0: // the full name's holds for both
		case *kind(&ofPlain) > 0:
			*s = *kind(&ofPlain)
		default:
			*s = general
			if bare {
				*n = general
			}
		}
	}
	return []modelCount{shared, byName}
}

// providerModelName is the name that a provider and a model count under together.
// The letter case of the provider does not matter in a request, nor here.
func providerModelName(providerID, model string) string {
	return strings.ToLower(providerID) + "/" + model
}

// fullNameLimits are the limits set for a model of providerID by its full name, in
// any letter case of the provider: one count has one limit. Where several
// spellings have a limit, the largest of each kind holds.
func fullNameLimits(set map[string]*tenant.RateLimitBucket, providerID, model string) tenant.RateLimitBucket {
	var out tenant.RateLimitBucket
	for name, b := range set {
		if len(name) != len(providerID)+1+len(model) {
			continue // the walk is over every saved name, for each request
		}
		if id, ok := strings.CutSuffix(name, "/"+model); b == nil || !ok || !strings.EqualFold(id, providerID) {
			continue
		}
		for _, kind := range limitKinds {
			*kind(&out) = max(*kind(&out), *kind(b))
		}
	}
	return out
}

// ofAnotherProvider reports whether the full name of a model of providerID is also
// a model that another provider lists. The organization can have saved providerID
// with capitals, and the other one lists the name with small letters.
func ofAnotherProvider(listed func(model string) []string, providerID, model string) bool {
	for _, name := range []string{providerID + "/" + model, providerModelName(providerID, model)} {
		if slices.ContainsFunc(listed(name), func(id string) bool { return !strings.EqualFold(id, providerID) }) {
			return true
		}
	}
	return false
}

// bucketOr is b with each limit that it does not set taken from other.
func bucketOr(b *tenant.RateLimitBucket, other tenant.RateLimitBucket) tenant.RateLimitBucket {
	if b == nil {
		return other
	}
	or := func(n, m int) int {
		if n > 0 {
			return n
		}
		return max(m, 0)
	}
	return tenant.RateLimitBucket{
		RPM: or(b.RPM, other.RPM), TPM: or(b.TPM, other.TPM), RPS: or(b.RPS, other.RPS),
		MaxConcurrent: or(b.MaxConcurrent, other.MaxConcurrent),
	}
}

// processKeyOnlyLimits enforces a key's own limits (rate_limit_rpm and
// rate_limit_tpm) for an organization that has no limits, but default_output_tokens,
// through MultiLimiter so key-level TPM is shared in Redis across replicas and emits
// x-ratelimit-*-tokens headers.
func (p *Plugin) processKeyOnlyLimits(ctx context.Context, rc *models.RequestContext, orgID, keyID string, keyOwnRPM, keyOwnTPM int64) pipeline.PluginResult {
	var checks []redisstate.LimitCheck
	var metas []checkMeta

	rpm := keyOwnRPM
	rpmName := limitKeyOwn
	if rpm == 0 {
		if n := stampedLimit(rc, metaPerKeyRPM); n > 0 {
			rpm, rpmName = n, limitPerKeyRPM
		}
	}
	if rpm == 0 && p.cfg.GlobalRPM > 0 {
		rpm, rpmName = int64(p.cfg.GlobalRPM), limitNodeRPM
	}
	scopeHeader := "key:" + keyID
	rpmKey := redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeKey, keyID, "rpm")
	tpmKey := redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeKey, keyID, "tpm")

	if rpm > 0 {
		checks = append(checks, redisstate.LimitCheck{
			Key:           rpmKey,
			Limit:         rpm,
			Cost:          1,
			WindowSeconds: redisstate.RPMWindowSeconds,
		})
		metas = append(metas, checkMeta{
			name:        rpmName,
			scopeKind:   tenant.RateLimitScopeKey,
			scopeHeader: scopeHeader,
			dimension:   dimRPM,
		})
	}
	estimate := p.estimateTokens(ctx, rc, nil)
	if keyOwnTPM > 0 {
		checks = append(checks, redisstate.LimitCheck{
			Key:           tpmKey,
			Limit:         keyOwnTPM,
			Cost:          estimate,
			WindowSeconds: redisstate.RPMWindowSeconds,
			Strict:        true,
		})
		metas = append(metas, checkMeta{
			name:         limitKeyOwnTPM,
			scopeKind:    tenant.RateLimitScopeKey,
			scopeHeader:  scopeHeader,
			dimension:    dimTPM,
			isKeyOwnTPM:  true,
			keyTokenMeta: true,
		})
	}
	if len(checks) == 0 {
		return pipeline.ResultContinue()
	}

	d := p.multi.AllowN(checks)
	if d.Local {
		p.recordRedisFallback("allow")
	}
	if !d.Allowed {
		c := checks[d.Refused]
		m := metas[d.Refused]
		p.recordRejection(m.scopeKind, m.dimension)
		stampRejectionMetadata(rc, m.scopeHeader, m.dimension)
		if m.isKeyOwnTPM {
			rc.Metadata["ratelimit_tokens_limit"] = strconv.FormatInt(c.Limit, 10)
			rc.Metadata["ratelimit_tokens_remaining"] = strconv.FormatInt(c.Remaining, 10)
			if c.Strict && c.Cost > c.Limit {
				return pipeline.ResultError(oversizedTokenLimitExceeded(m.name, m.scopeHeader, c.Limit, c.Cost, true))
			}
			return pipeline.ResultError(keyTokenLimitExceeded(m.scopeHeader, c.Limit, c.Remaining, c.ResetSeconds))
		}
		if c.Strict && c.Cost > c.Limit {
			return pipeline.ResultError(oversizedTokenLimitExceeded(m.name, m.scopeHeader, c.Limit, c.Cost, false))
		}
		return pipeline.ResultError(rateLimitExceeded(m.name, m.scopeHeader, m.dimension, c.Limit, c.Remaining, c.ResetSeconds))
	}

	p.applyAdmittedHeadersAndHold(ctx, rc, checks, metas, nil, nil, "", false, d, estimate)
	return pipeline.ResultContinue()
}

// processMultiScope evaluates every configured dimension (RPM, RPS, TPM,
// max_concurrent) across org, team, key, user, and model scopes atomically:
// every active scope must have room, or zero counters/leases are consumed.
func (p *Plugin) processMultiScope(
	ctx context.Context,
	rc *models.RequestContext,
	orgID string,
	orgRL *tenant.RateLimitConfig,
	keyID, realKeyID string,
	keyOwnRPM, keyOwnTPM int64,
) pipeline.PluginResult {
	var checks []redisstate.LimitCheck
	var metas []checkMeta
	var leaseChecks []redisstate.LeaseCheck
	var leaseMetas []leaseMeta

	byEstimate := orgRL.AdmitsByEstimate()
	addCounter := func(key string, limit, cost, windowSec int64, meta checkMeta) {
		if limit <= 0 {
			return
		}
		checks = append(checks, redisstate.LimitCheck{
			Key:           key,
			Limit:         limit,
			Cost:          cost,
			WindowSeconds: windowSec,
			Strict:        byEstimate && meta.dimension == dimTPM,
		})
		metas = append(metas, meta)
	}
	addLease := func(key string, limit int64, meta leaseMeta) {
		if limit <= 0 {
			return
		}
		leaseChecks = append(leaseChecks, redisstate.LeaseCheck{Key: key, Limit: limit})
		leaseMetas = append(leaseMetas, meta)
	}

	// Resolve effective buckets across all 5 request-level scopes.
	orgBucket := orgRL.EffectiveOrgBucket()

	teamID := requestTeamID(rc)
	var teamBucket tenant.RateLimitBucket
	if teamID != "" {
		teamBucket = orgRL.ResolveBucket(tenant.RateLimitScopeTeam, teamID)
	}

	var keyBucket tenant.RateLimitBucket
	if realKeyID != "" {
		keyBucket = orgRL.ResolveBucket(tenant.RateLimitScopeKey, keyLookupKeys(rc)...)
	}
	effKeyRPM := keyOwnRPM
	effKeyRPMName := limitKeyOwn
	if effKeyRPM == 0 && keyBucket.RPM > 0 {
		effKeyRPM, effKeyRPMName = int64(keyBucket.RPM), limitPerKeyRPM
	}
	if effKeyRPM == 0 && p.cfg.GlobalRPM > 0 {
		effKeyRPM, effKeyRPMName = int64(p.cfg.GlobalRPM), limitNodeRPM
	}
	effKeyTPM := keyOwnTPM
	effKeyTPMName := limitKeyOwnTPM
	effKeyIsOwnTPM := keyOwnTPM > 0
	if effKeyTPM == 0 && keyBucket.TPM > 0 {
		effKeyTPM, effKeyTPMName = int64(keyBucket.TPM), limitPerKeyTPM
	}

	userID := requestUserID(rc, orgRL.LimitsUsersByName())
	var userBucket tenant.RateLimitBucket
	if userID != "" {
		userBucket = orgRL.ResolveBucket(tenant.RateLimitScopeUser, userID)
	}

	modelNames, nModels := requestModels(rc)
	type modelLimit struct {
		modelCount
		visible string
	}
	var modelLimits []modelLimit
	listed := func(model string) []string { return p.providersListing(orgID, model) }
	hasModelTPM := false
	if !orgRL.LimitsModelsByName() {
		nModels = 0
		if names := modelsNamed(rc); orgRL.PerModelRPM > 0 {
			for _, name := range names {
				modelLimits = append(modelLimits, modelLimit{modelCount{tenant.RateLimitScopeModel, name, tenant.RateLimitBucket{RPM: orgRL.PerModelRPM}}, names[0]})
			}
		}
	}
	for i, sent := range modelNames[:nModels] {
		// A routing override renamed rc.Model to rc.RoutedModel: a refusal names
		// rc.Model, so hidden routing targets are never disclosed to callers.
		visible := sent
		if i > 0 && rc.Model != "" {
			visible = rc.Model
		}
		for _, c := range modelCounts(orgRL, sent, rc.Provider, rc.Metadata["routing_variant"], listed) {
			hasModelTPM = hasModelTPM || c.limits.TPM > 0
			if at := slices.IndexFunc(modelLimits, func(l modelLimit) bool { return l.scope == c.scope && l.name == c.name }); at >= 0 {
				modelLimits[at].limits = bucketOr(&modelLimits[at].limits, c.limits)
				continue
			}
			modelLimits = append(modelLimits, modelLimit{c, visible})
		}
	}

	// Estimate tokens only when at least one active scope has a TPM limit.
	needsTPM := orgBucket.TPM > 0 || teamBucket.TPM > 0 || effKeyTPM > 0 || userBucket.TPM > 0 || hasModelTPM
	var estimate int64
	if needsTPM {
		estimate = p.heldTokens(ctx, rc, orgRL, byEstimate)
	}

	// 1. Org scope.
	addCounter(redisstate.OrgScopeKey(orgID, "rpm"), int64(orgBucket.RPM), 1, redisstate.RPMWindowSeconds,
		checkMeta{name: limitOrgRPM, scopeKind: tenant.RateLimitScopeOrg, scopeHeader: "org", dimension: dimRPM})
	addCounter(redisstate.OrgScopeKey(orgID, "rps"), int64(orgBucket.RPS), 1, redisstate.RPSWindowSeconds,
		checkMeta{name: limitOrgRPS, scopeKind: tenant.RateLimitScopeOrg, scopeHeader: "org", dimension: dimRPS})
	addCounter(redisstate.OrgScopeKey(orgID, "tpm"), int64(orgBucket.TPM), estimate, redisstate.RPMWindowSeconds,
		checkMeta{name: limitOrgTPM, scopeKind: tenant.RateLimitScopeOrg, scopeHeader: "org", dimension: dimTPM})
	addLease(redisstate.OrgScopeKey(orgID, "conc"), int64(orgBucket.MaxConcurrent),
		leaseMeta{name: limitOrgConcurrent, scopeKind: tenant.RateLimitScopeOrg, scopeHeader: "org"})

	// 2. Team scope.
	if teamID != "" {
		sh := "team:" + teamID
		addCounter(redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeTeam, teamID, "rpm"), int64(teamBucket.RPM), 1, redisstate.RPMWindowSeconds,
			checkMeta{name: limitTeamRPM, scopeKind: tenant.RateLimitScopeTeam, scopeHeader: sh, dimension: dimRPM})
		addCounter(redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeTeam, teamID, "rps"), int64(teamBucket.RPS), 1, redisstate.RPSWindowSeconds,
			checkMeta{name: limitTeamRPS, scopeKind: tenant.RateLimitScopeTeam, scopeHeader: sh, dimension: dimRPS})
		addCounter(redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeTeam, teamID, "tpm"), int64(teamBucket.TPM), estimate, redisstate.RPMWindowSeconds,
			checkMeta{name: limitTeamTPM, scopeKind: tenant.RateLimitScopeTeam, scopeHeader: sh, dimension: dimTPM})
		addLease(redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeTeam, teamID, "conc"), int64(teamBucket.MaxConcurrent),
			leaseMeta{name: limitTeamConcurrent, scopeKind: tenant.RateLimitScopeTeam, scopeHeader: sh})
	}

	// 3. Key scope.
	keyScopeHeader := "key:" + keyID
	counterKeyID := realKeyID
	if counterKeyID == "" {
		counterKeyID = keyID
	}
	if realKeyID != "" {
		counterKeyID = keyCountName(orgRL, counterKeyID, keyLookupKeys(rc)...)
	}
	addCounter(redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeKey, counterKeyID, "rpm"), effKeyRPM, 1, redisstate.RPMWindowSeconds,
		checkMeta{name: effKeyRPMName, scopeKind: tenant.RateLimitScopeKey, scopeHeader: keyScopeHeader, dimension: dimRPM})
	if realKeyID != "" {
		addCounter(redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeKey, counterKeyID, "rps"), int64(keyBucket.RPS), 1, redisstate.RPSWindowSeconds,
			checkMeta{name: limitKeyRPS, scopeKind: tenant.RateLimitScopeKey, scopeHeader: keyScopeHeader, dimension: dimRPS})
		addLease(redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeKey, counterKeyID, "conc"), int64(keyBucket.MaxConcurrent),
			leaseMeta{name: limitPerKeyParallel, scopeKind: tenant.RateLimitScopeKey, scopeHeader: keyScopeHeader})
	}
	if effKeyTPM > 0 && (realKeyID != "" || effKeyIsOwnTPM) {
		addCounter(redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeKey, counterKeyID, "tpm"), effKeyTPM, estimate, redisstate.RPMWindowSeconds,
			checkMeta{
				name:         effKeyTPMName,
				scopeKind:    tenant.RateLimitScopeKey,
				scopeHeader:  keyScopeHeader,
				dimension:    dimTPM,
				isKeyOwnTPM:  effKeyIsOwnTPM,
				keyTokenMeta: effKeyIsOwnTPM,
			})
	}

	// 4. User scope.
	if userID != "" {
		sh := "user:" + userID
		addCounter(redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeUser, userID, "rpm"), int64(userBucket.RPM), 1, redisstate.RPMWindowSeconds,
			checkMeta{name: limitPerUser, scopeKind: tenant.RateLimitScopeUser, scopeHeader: sh, dimension: dimRPM})
		addCounter(redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeUser, userID, "rps"), int64(userBucket.RPS), 1, redisstate.RPSWindowSeconds,
			checkMeta{name: limitUserRPS, scopeKind: tenant.RateLimitScopeUser, scopeHeader: sh, dimension: dimRPS})
		addCounter(redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeUser, userID, "tpm"), int64(userBucket.TPM), estimate, redisstate.RPMWindowSeconds,
			checkMeta{name: limitUserTPM, scopeKind: tenant.RateLimitScopeUser, scopeHeader: sh, dimension: dimTPM})
		addLease(redisstate.OrgEntityKey(orgID, tenant.RateLimitScopeUser, userID, "conc"), int64(userBucket.MaxConcurrent),
			leaseMeta{name: limitUserConcurrent, scopeKind: tenant.RateLimitScopeUser, scopeHeader: sh})
	}

	// 5. Model scope (requested model + routed override model).
	for _, l := range modelLimits {
		sh := "model:" + l.visible
		addCounter(redisstate.OrgEntityKey(orgID, l.scope, l.name, "rpm"), int64(l.limits.RPM), 1, redisstate.RPMWindowSeconds,
			checkMeta{name: limitPerModel, scopeKind: tenant.RateLimitScopeModel, scopeHeader: sh, dimension: dimRPM})
		addCounter(redisstate.OrgEntityKey(orgID, l.scope, l.name, "rps"), int64(l.limits.RPS), 1, redisstate.RPSWindowSeconds,
			checkMeta{name: limitModelRPS, scopeKind: tenant.RateLimitScopeModel, scopeHeader: sh, dimension: dimRPS})
		addCounter(redisstate.OrgEntityKey(orgID, l.scope, l.name, "tpm"), int64(l.limits.TPM), estimate, redisstate.RPMWindowSeconds,
			checkMeta{name: limitModelTPM, scopeKind: tenant.RateLimitScopeModel, scopeHeader: sh, dimension: dimTPM})
		addLease(redisstate.OrgEntityKey(orgID, l.scope, l.name, "conc"), int64(l.limits.MaxConcurrent),
			leaseMeta{name: limitModelConc, scopeKind: tenant.RateLimitScopeModel, scopeHeader: sh})
	}

	// Acquire all concurrency leases atomically before touching any counter.
	var leaseID string
	var leaseLocal bool
	var leaseKeys []string
	if len(leaseChecks) > 0 {
		leaseID = newLeaseID()
		ld := p.acquireLeases(leaseChecks, leaseID)
		if !ld.Allowed {
			c := leaseChecks[ld.Refused]
			m := leaseMetas[ld.Refused]
			p.recordRejection(m.scopeKind, dimConcurrency)
			stampRejectionMetadata(rc, m.scopeHeader, dimConcurrency)
			return pipeline.ResultError(rateLimitExceeded(m.name, m.scopeHeader, dimConcurrency, c.Limit, c.Remaining, 1))
		}
		leaseLocal = ld.Local
		leaseKeys = make([]string, len(leaseChecks))
		for i, lc := range leaseChecks {
			leaseKeys[i] = lc.Key
		}
	}

	// Check all RPM, RPS, and TPM counters atomically in one Redis Lua call.
	var d redisstate.LimitDecision
	if len(checks) > 0 {
		d = p.multi.AllowN(checks)
		if d.Local {
			p.recordRedisFallback("allow")
		}
		if !d.Allowed {
			p.releaseLeases(leaseKeys, leaseID, leaseLocal)
			c := checks[d.Refused]
			m := metas[d.Refused]
			p.recordRejection(m.scopeKind, m.dimension)
			stampRejectionMetadata(rc, m.scopeHeader, m.dimension)
			if m.isKeyOwnTPM {
				rc.Metadata["ratelimit_tokens_limit"] = strconv.FormatInt(c.Limit, 10)
				rc.Metadata["ratelimit_tokens_remaining"] = strconv.FormatInt(c.Remaining, 10)
				if c.Strict && c.Cost > c.Limit {
					return pipeline.ResultError(oversizedTokenLimitExceeded(m.name, m.scopeHeader, c.Limit, c.Cost, true))
				}
				return pipeline.ResultError(keyTokenLimitExceeded(m.scopeHeader, c.Limit, c.Remaining, c.ResetSeconds))
			}
			if c.Strict && c.Cost > c.Limit {
				return pipeline.ResultError(oversizedTokenLimitExceeded(m.name, m.scopeHeader, c.Limit, c.Cost, false))
			}
			return pipeline.ResultError(rateLimitExceeded(m.name, m.scopeHeader, m.dimension, c.Limit, c.Remaining, c.ResetSeconds))
		}
	}

	p.applyAdmittedHeadersAndHold(ctx, rc, checks, metas, leaseChecks, leaseKeys, leaseID, leaseLocal, d, estimate)
	return pipeline.ResultContinue()
}

func (p *Plugin) applyAdmittedHeadersAndHold(
	ctx context.Context,
	rc *models.RequestContext,
	checks []redisstate.LimitCheck,
	metas []checkMeta,
	leaseChecks []redisstate.LeaseCheck,
	leaseKeys []string,
	leaseID string,
	leaseLocal bool,
	d redisstate.LimitDecision,
	estimate int64,
) {
	// Report the tightest remaining counter per dimension.
	rpmIdx, tpmIdx, rpsIdx := -1, -1, -1
	var tpmKeys []string
	setKeyTokenMeta := false
	for i := range checks {
		switch metas[i].dimension {
		case dimRPM:
			if rpmIdx < 0 || checks[i].Remaining < checks[rpmIdx].Remaining {
				rpmIdx = i
			}
		case dimTPM:
			tpmKeys = append(tpmKeys, checks[i].Key)
			if metas[i].keyTokenMeta {
				setKeyTokenMeta = true
			}
			if tpmIdx < 0 || checks[i].Limit-checks[i].Used < checks[tpmIdx].Limit-checks[tpmIdx].Used {
				tpmIdx = i
			}
		case dimRPS:
			if rpsIdx < 0 || checks[i].Remaining < checks[rpsIdx].Remaining {
				rpsIdx = i
			}
		}
	}

	if rpmIdx >= 0 {
		rc.Metadata["ratelimit_limit"] = strconv.FormatInt(checks[rpmIdx].Limit, 10)
		rc.Metadata["ratelimit_remaining"] = strconv.FormatInt(checks[rpmIdx].Remaining, 10)
		rc.Metadata["ratelimit_reset"] = strconv.Itoa(checks[rpmIdx].ResetSeconds)
	}
	if rpsIdx >= 0 {
		rc.SetResponseHeader("x-ratelimit-limit-rps", strconv.FormatInt(checks[rpsIdx].Limit, 10))
		rc.SetResponseHeader("x-ratelimit-remaining-rps", strconv.FormatInt(checks[rpsIdx].Remaining, 10))
		rc.SetResponseHeader("x-ratelimit-reset-rps", strconv.Itoa(checks[rpsIdx].ResetSeconds))
	}
	if tpmIdx >= 0 {
		if st, ok := rc.RateLimitState.(*requestState); ok && st != nil {
			st.showsKey = false
		}
		limitStr := strconv.FormatInt(checks[tpmIdx].Limit, 10)
		remStr := strconv.FormatInt(checks[tpmIdx].Remaining, 10)
		rc.SetResponseHeader("x-ratelimit-limit-tokens", limitStr)
		rc.SetResponseHeader("x-ratelimit-remaining-tokens", remStr)
		rc.SetResponseHeader("x-ratelimit-reset-tokens", strconv.Itoa(checks[tpmIdx].ResetSeconds))
		if setKeyTokenMeta {
			rc.Metadata["ratelimit_tokens_limit"] = limitStr
			rc.Metadata["ratelimit_tokens_remaining"] = remStr
		}
	}
	if len(leaseChecks) > 0 {
		concIdx := 0
		for i := 1; i < len(leaseChecks); i++ {
			if leaseChecks[i].Remaining < leaseChecks[concIdx].Remaining {
				concIdx = i
			}
		}
		rc.SetResponseHeader("x-ratelimit-limit-concurrency", strconv.FormatInt(leaseChecks[concIdx].Limit, 10))
		rc.SetResponseHeader("x-ratelimit-remaining-concurrency", strconv.FormatInt(leaseChecks[concIdx].Remaining, 10))
	}

	if len(tpmKeys) == 0 && len(leaseKeys) == 0 {
		return
	}

	var stopKeepalive func()
	if len(leaseKeys) > 0 {
		p.activeLeases.Add(int64(len(leaseKeys)))
		if p.multiConc != nil {
			keepaliveCtx, cancelKeepalive := context.WithTimeout(context.WithoutCancel(ctx), maxLeaseKeepaliveDuration)
			stopLoop := redisstate.StartLeaseKeepalive(
				keepaliveCtx, p.multiConc, leaseKeys, leaseID, leaseLocal,
				redisstate.DefaultLeaseTTL, redisstate.DefaultLeaseRenewInterval,
			)
			stopKeepalive = func() {
				stopLoop()
				cancelKeepalive()
			}
		}
	}

	var tpmRemaining int64
	if tpmIdx >= 0 {
		tpmRemaining = checks[tpmIdx].Limit - checks[tpmIdx].Used
	}
	hold := &requestHold{
		plugin:          p,
		tpmKeys:         tpmKeys,
		estimate:        estimate,
		byEstimate:      p.admitsByEstimate(requestOrgID(rc)),
		decision:        d,
		remaining:       tpmRemaining,
		setKeyTokenMeta: setKeyTokenMeta,
		leaseKeys:       leaseKeys,
		leaseID:         leaseID,
		leaseLocal:      leaseLocal,
		stopKeepalive:   stopKeepalive,
	}
	st := p.getOrInitState(rc)
	st.mu.Lock()
	st.requestHold = hold
	st.mu.Unlock()
}

func (p *Plugin) getModelDB() *modeldb.ModelDB {
	p.mu.RLock()
	fn := p.modelDB
	p.mu.RUnlock()
	if fn == nil {
		return nil
	}
	return fn()
}

// heldTokens is what a call holds against the limits of tokens while it runs: the estimate
// that has to fit under them, when the organization has chosen that, else what the call
// asks for at most, so that the calls which come meanwhile see it. Then a call that goes to
// the provider as it came holds nothing, and counts its usage when it is done.
func (p *Plugin) heldTokens(ctx context.Context, rc *models.RequestContext, orgRL *tenant.RateLimitConfig, byEstimate bool) int64 {
	if byEstimate {
		return p.estimateTokens(ctx, rc, orgRL)
	}
	switch {
	case rc.Request != nil:
		held := int64(tokenizer.EstimateTokens(rc.Request.RequiredMessages()))
		for _, asked := range []*int{rc.Request.MaxCompletionTokens, rc.Request.MaxTokens} {
			if asked != nil && *asked > 0 {
				return held + int64(*asked)
			}
		}
		return held
	case rc.EmbeddingRequest != nil:
		return estimateEmbeddingTokens(rc.EmbeddingRequest)
	}
	return 0
}

// estimateTokens computes the pre-request token reservation for TPM limits
// across Chat, Completions, Embeddings, Anthropic Messages, OpenAI Responses,
// and Gemini /v1beta (using rc.PassThrough.ChatRequest on native pass-through
// routes). Output tokens use explicit max_completion_tokens / max_tokens, else
// min(modelDB.MaxOutputTokens, cap) with cap = the org's default_output_tokens
// and fallback min(1024, cap) for unknown models. With default_output_tokens
// unset (or no org config, as for a key's own rate_limit_tpm) nothing is
// reserved for output, so a request without max_tokens holds its prompt only.
// The call has to fit under the limit first, so its text counts as
// tokenizer.EstimateDenseTokens counts it.
func (p *Plugin) estimateTokens(ctx context.Context, rc *models.RequestContext, orgRL *tenant.RateLimitConfig) int64 {
	if rc == nil {
		return 0
	}
	// Counting tokens uses none, whatever the prompt's size. A count is still a
	// request, and is refused once the minute's tokens are spent.
	switch rc.EndpointType {
	case "anthropic_count_tokens", "genai_count_tokens":
		return 0
	}
	switch {
	case rc.Request != nil:
		input := int64(tokenizer.EstimateDenseTokens(rc.Request.RequiredMessages()))
		return input + p.estimateOutputTokens(rc, rc.Request.MaxCompletionTokens, rc.Request.MaxTokens, orgRL)
	case rc.EmbeddingRequest != nil:
		return estimateEmbeddingTokens(rc.EmbeddingRequest)
	case rc.PassThrough != nil:
		if texts, ok := rc.PassThrough.(interface {
			EachText(func(role, text string)) bool
		}); ok {
			input := int64(tokenizer.EstimateTokens(nil))
			if texts.EachText(func(role, text string) { input += int64(tokenizer.EstimateText(role, text)) }) {
				return input + p.estimateOutputTokens(rc, nil, nil, orgRL)
			}
		}
		chatReq, _ := rc.PassThrough.ChatRequest(ctx)
		if chatReq != nil {
			input := int64(tokenizer.EstimateDenseTokens(chatReq.Messages))
			return input + p.estimateOutputTokens(rc, chatReq.MaxCompletionTokens, chatReq.MaxTokens, orgRL)
		}
	}
	return 0
}

func (p *Plugin) estimateOutputTokens(rc *models.RequestContext, maxCompletion, maxTokens *int, orgRL *tenant.RateLimitConfig) int64 {
	switch rc.EndpointType {
	case "embedding", "genai_embed", "anthropic_count_tokens", "genai_count_tokens", "video":
		return 0
	}
	if maxCompletion != nil && *maxCompletion > 0 {
		return int64(*maxCompletion)
	}
	if maxTokens != nil && *maxTokens > 0 {
		return int64(*maxTokens)
	}
	capTokens := int64(orgRL.EffectiveDefaultOutputTokens())
	if capTokens <= 0 {
		return 0
	}
	if mdb := p.getModelDB(); mdb != nil {
		for _, m := range []string{rc.RoutedModel, rc.Model} {
			if m == "" {
				continue
			}
			if _, maxOut, ok := mdb.GetLimits(m); ok && maxOut > 0 {
				if int64(maxOut) < capTokens {
					return int64(maxOut)
				}
				return capTokens
			}
		}
	}
	if int64(tenant.FallbackTPMOutputTokens) < capTokens {
		return int64(tenant.FallbackTPMOutputTokens)
	}
	return capTokens
}

func estimateEmbeddingTokens(req *models.EmbeddingRequest) int64 {
	if req == nil || len(req.Input) == 0 {
		return 0
	}
	var single string
	if json.Unmarshal(req.Input, &single) == nil {
		if single == "" {
			return 0
		}
		n := len(strings.Fields(single))*13/10 + 1
		if c := (len(single) + 3) / 4; c > n {
			n = c
		}
		return int64(n)
	}
	var list []string
	if json.Unmarshal(req.Input, &list) == nil {
		var total int64
		for _, s := range list {
			if s == "" {
				continue
			}
			n := len(strings.Fields(s))*13/10 + 1
			if c := (len(s) + 3) / 4; c > n {
				n = c
			}
			total += int64(n)
		}
		if total > 0 {
			return total
		}
	}
	return int64(len(req.Input)/4 + 1)
}

// usedTokens is the request's token usage, when its response reported one. A
// withheld answer's usage counts: the provider gave it (answerUsage).
func usedTokens(rc *models.RequestContext) (int64, bool) {
	if rc == nil {
		return 0, false
	}
	if u := answerUsage(rc); u != nil {
		if u.TotalTokens > 0 {
			return int64(u.TotalTokens), true
		}
		return int64(u.PromptTokens + u.CompletionTokens), true
	}
	if rc.EmbeddingResponse != nil && rc.EmbeddingResponse.Usage != nil {
		u := rc.EmbeddingResponse.Usage
		if u.TotalTokens > 0 {
			return int64(u.TotalTokens), true
		}
		return int64(u.PromptTokens), true
	}
	return 0, false
}

func newLeaseID() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}
