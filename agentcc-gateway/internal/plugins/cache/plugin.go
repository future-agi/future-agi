package cache

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"maps"
	"reflect"
	"slices"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/servertools"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	anthropictrans "github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
)

// Plugin is a pipeline plugin that caches non-streaming chat completion responses.
// Supports dual-layer: L1 exact match + L2 text match (named "semantic").
// Supports pluggable backends via cache.Backend and cache.SemanticBackend interfaces.
type Plugin struct {
	store                cache.Backend
	semanticStore        cache.SemanticBackend
	edgeHandler          *EdgeCacheHandler
	defaultTTL           time.Duration
	tenantStore          *tenant.Store // nil-safe; bypasses caching for selected key policies
	keyPolicies          KeyPolicySelection
	hitPermissionChecker HitPermissionChecker
}

// KeyPolicySelection answers, for a request, whether the guardrails select
// key policies for its key in the org revision they serve it
// (guardrails.GuardrailPlugin.SelectsKeyPolicies).
type KeyPolicySelection interface {
	SelectsKeyPolicies(rc *models.RequestContext) bool
}

// New creates a new cache plugin with a pluggable backend.
func New(store cache.Backend, defaultTTL time.Duration) *Plugin {
	if defaultTTL <= 0 {
		defaultTTL = 5 * time.Minute
	}
	return &Plugin{
		store:      store,
		defaultTTL: defaultTTL,
	}
}

// NewFromStore creates a cache plugin from an existing in-memory Store (backward compat).
func NewFromStore(store *cache.Store, defaultTTL time.Duration) *Plugin {
	return New(cache.NewMemoryBackend(store), defaultTTL)
}

// SetSemanticStore adds a semantic cache layer (L2) via the SemanticBackend interface.
func (p *Plugin) SetSemanticStore(s cache.SemanticBackend) {
	p.semanticStore = s
}

// SetSemanticStoreFromConcrete wraps an existing SemanticStore as a SemanticBackend (backward compat).
func (p *Plugin) SetSemanticStoreFromConcrete(s *cache.SemanticStore) {
	p.semanticStore = cache.NewMemorySemanticBackend(s)
}

// SetTenantStore lets the cache see the org's guardrail key policies. Cache
// hits skip pre-stage guardrails, so selected keys bypass every cache layer,
// including Monitor policies whose checks must observe each request.
func (p *Plugin) SetTenantStore(s *tenant.Store) {
	p.tenantStore = s
}

// SetKeyPolicySelection lets the cache see the key policies of the org
// revision the guardrails serve each request. The guardrails serve a request
// the revision they last published, which can still select a policy the
// store has already dropped while its replacement builds; a hit would then
// skip that policy's pre-stage checks.
func (p *Plugin) SetKeyPolicySelection(s KeyPolicySelection) {
	p.keyPolicies = s
}

// SetEdgeHandler configures edge (CDN) caching support.
func (p *Plugin) SetEdgeHandler(h *EdgeCacheHandler) {
	p.edgeHandler = h
}

func (p *Plugin) Name() string { return "cache" }

// Priority 37: after auth (20), RBAC (30), the request quota (33), guardrails
// (34) and tool policy (36), before budget, validation and rate limit. A hit skips the
// plugins after it; the checks on the request have read it first
// (guardrails.GuardrailPlugin's Priority and toolpolicy's Priority), and the checks on the answer read
// the cached answer.
func (p *Plugin) Priority() int { return 37 }

// IsPostCommit makes the cache a publisher: the engine stores a response only
// after every sequential response-side plugin, the output guardrails and the
// accounting plugins among them, has accepted it, so the next identical
// request is never served a response one of them refused.
func (p *Plugin) IsPostCommit() bool { return true }

// ProcessRequest checks the cache for a hit before the provider call, and
// sets HeaderCacheStatus on every request it does not refuse. The internal
// cache_status values are unchanged: the pipeline's cache-hit skip and the
// cost, otel and prometheus plugins read them.
func (p *Plugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	// Outputs are authoritative, not caller metadata or state from an earlier
	// invocation. In particular, a bypass must leave no key eligible for store.
	clearCacheMetadata(rc)
	// ZDR / model-bundle requests MUST never read from or write to response caches
	// so prompts and completions are never retained in gateway memory or Redis.
	if models.BundleZDR(rc) || rc.Privacy.LogStorageDisabled() {
		setStatus(rc, "skip_zdr")
		return pipeline.ResultContinue()
	}
	fp, bypass := p.keyPolicyCacheState(rc)
	if bypass {
		skipKeyPolicyCache(rc)
		return pipeline.ResultContinue()
	}

	controls, apiErr := parseControls(rc)
	if apiErr != nil {
		return pipeline.ResultError(apiErr)
	}

	// Per-org cache override: if the org has disabled caching, skip entirely.
	if rc.Metadata["org_cache_disabled"] == "true" {
		setStatus(rc, "skip_org_disabled")
		return pipeline.ResultContinue()
	}

	// Streaming requests, and handlers whose response cannot be rebuilt from a
	// cached entry, bypass cache.
	if rc.IsStream || rc.Flags.CacheBypass {
		setStatus(rc, "skip")
		return pipeline.ResultContinue()
	}

	// Cache-Control: no-store skips caching entirely.
	if cc, ok := rc.Metadata["cache_control"]; ok && strings.Contains(strings.ToLower(cc), "no-store") {
		setStatus(rc, "skip")
		return pipeline.ResultContinue()
	}

	if rc.Request == nil {
		setStatus(rc, "skip")
		return pipeline.ResultContinue()
	}

	// x-agentcc-cache: bypass neither reads nor writes: no key is set, so
	// ProcessResponse stores nothing.
	if controls.bypass {
		setStatus(rc, "skip_bypass")
		return pipeline.ResultContinue()
	}

	// Build cache key: the caller's own key when it sent one, else the
	// request's. The org partition comes first in both, so that nothing a
	// caller controls (namespace header, cache key header, model, messages)
	// can reach another org's entries.
	rc.Metadata[keyPoliciesMetadata] = fp
	scope := orgScope(rc)
	namespace := namespaceWithKeyPolicies(cacheNamespace(rc), fp)
	routedNamespace := namespaceWithRouting(namespace, rc)
	var key string
	if controls.key != "" {
		key = buildCustomCacheKey(scope, namespace, controls.key)
	} else {
		key = BuildCacheKey(scope, routedNamespace, rc.Request)
		if key == "" {
			setStatus(rc, "skip")
			return pipeline.ResultContinue()
		}
	}
	key = qualifyLogprobsKey(key, rc)
	rc.Metadata["cache_key"] = key
	rc.Metadata[cacheInitializedMetadata] = "true"
	rc.Metadata[outputLimitsMetadata] = outputLimits(rc.Request)
	if controls.key != "" && capbudget.RequestAdmission(rc) != nil {
		// A strict budget has set its limit already, and a caller's own key does
		// not hold it. No limits spell this, so it counts as a changed limit.
		rc.Metadata[outputLimitsMetadata] = "strict budget"
	}
	if p.semanticStore != nil && fp == "" && orgSemanticEnabled(rc) {
		// Fixed now so ProcessResponse stores under it even on force-refresh or
		// after later plugins rewrite rc.Request.
		rc.Metadata["cache_semantic_partition"] = semanticPartition(scope, routedNamespace, rc.Request)
	}

	// Force-refresh: skip cache read (including conditional hits) but still write later.
	forceRefresh := rc.Metadata["cache_force_refresh"] == "true"
	noCache := false
	if cc, ok := rc.Metadata["cache_control"]; ok && strings.Contains(strings.ToLower(cc), "no-cache") {
		noCache = true
	}

	if forceRefresh || noCache {
		setStatus(rc, "miss")
		return pipeline.ResultContinue()
	}

	// Edge cache: check conditional request (If-None-Match → 304) only when
	// the request is synchronous, eligible, and the entry still exists in the
	// cache store (never revalidate expired, evicted, or output-blocked entries).
	// Load the stored response into rc.Response so post-plugins (including output
	// guardrails) inspect it before the handler answers 304 Not Modified.
	// The ETag covers the stored entry, so a refill under the same key does not
	// revalidate a worker's older body.
	stored, storedOK := p.store.Get(key)
	if storedOK {
		servedModel, servedProvider := extractServedOrigin(stored)
		if !p.servedOriginAllowed(ctx, rc, servedModel, servedProvider) {
			storedOK = false
		}
	}
	if storedOK && p.edgeHandler != nil && p.edgeHandler.IsEnabled() && rc.Metadata["edge_cache_async"] != "true" && p.edgeHandler.IsEligible(rc) {
		if ifNoneMatch, ok := rc.Metadata["if_none_match"]; ok {
			if p.edgeHandler.CheckConditional(rc, ifNoneMatch, stored) {
				resp := stripServedOrigin(restoreCarriage(rc, cacheResponse(rc, stored)))
				rc.Response = resp
				rc.Flags.CacheHit = true
				setStatus(rc, "hit_conditional")
				rc.Metadata["cost"] = "0.000000"
				rc.Metadata["cost_source"] = "cache_hit"
				p.edgeHandler.SetHeaders(rc, "HIT", stored)
				return pipeline.ResultShortCircuit(resp)
			}
		}
	}

	// L1: Check exact-match cache.
	if storedOK {
		resp := stripServedOrigin(restoreCarriage(rc, cacheResponse(rc, stored)))
		rc.Response = resp
		rc.Flags.CacheHit = true
		setStatus(rc, "hit_exact")
		rc.Metadata["cost"] = "0.000000"
		rc.Metadata["cost_source"] = "cache_hit"

		// Edge cache headers.
		if p.edgeHandler != nil {
			p.edgeHandler.SetHeaders(rc, "HIT", stored)
		}

		return pipeline.ResultShortCircuit(resp)
	}

	// L2: Check semantic cache, which agent traffic, caller-chosen keys,
	// and orgs without semantic opt-in never use.
	if p.semanticStore != nil && fp == "" && fuzzyAllowed(rc, controls) && orgSemanticEnabled(rc) {
		if text := extractLastUserMessage(rc.Request); cache.HasWords(text) {
			if stored := p.semanticStore.Search(scope, text, rc.Metadata["cache_semantic_partition"]); stored != nil {
				servedModel, servedProvider := extractServedOrigin(stored)
				if p.servedOriginAllowed(ctx, rc, servedModel, servedProvider) {
					resp := stripServedOrigin(restoreCarriage(rc, cacheResponse(rc, stored)))
					rc.Response = resp
					rc.Flags.CacheHit = true
					setStatus(rc, "hit_semantic")
					rc.Metadata["cost"] = "0.000000"
					rc.Metadata["cost_source"] = "cache_hit"
					// Only the same text matches. The trace attribute and the
					// request log keep the value.
					rc.Metadata["cache_similarity"] = "1.0000"

					// No ETag: this entry was stored under another request's key,
					// so it must not be revalidated against this request's key.
					if p.edgeHandler != nil {
						p.edgeHandler.SetHeaders(rc, "HIT", nil)
					}

					return pipeline.ResultShortCircuit(resp)
				}
			}
		}
	}

	setStatus(rc, "miss")
	return pipeline.ResultContinue()
}

// ProcessResponse stores the response in the cache after a provider call.
func (p *Plugin) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	// Recheck assignment: a policy may have been added since lookup. A request
	// that bypassed lookup stays bypassed even if its policies were revoked.
	currentFP, bypass := p.keyPolicyCacheState(rc)
	if bypass || rc.Metadata["cache_status"] == "skip_key_policy" {
		skipKeyPolicyCache(rc)
		return pipeline.ResultContinue()
	}
	// Never retain edge cache headers on an errored request (including an output
	// guardrail blocking a cached hit).
	if len(rc.Errors) > 0 {
		clearEdgeCacheMetadata(rc)
		return pipeline.ResultContinue()
	}
	// Post plugins can run without this plugin's request stage. A cache_key
	// alone is not evidence that lookup initialized a cacheable request.
	if rc.Metadata[cacheInitializedMetadata] != "true" {
		return pipeline.ResultContinue()
	}
	if currentFP != rc.Metadata[keyPoliciesMetadata] {
		return pipeline.ResultContinue()
	}

	// Skip if already a cache hit, streaming, cache-bypass, ZDR/bundle, or no response.
	if rc.Flags.CacheHit || rc.IsStream || rc.Flags.CacheBypass || rc.Response == nil || models.BundleZDR(rc) || rc.Privacy.LogStorageDisabled() {
		return pipeline.ResultContinue()
	}

	// Skip if org has disabled caching.
	if rc.Metadata["org_cache_disabled"] == "true" {
		return pipeline.ResultContinue()
	}

	// Skip if no-store.
	if cc, ok := rc.Metadata["cache_control"]; ok && strings.Contains(strings.ToLower(cc), "no-store") {
		return pipeline.ResultContinue()
	}

	// Skip if there were errors.
	if len(rc.Errors) > 0 {
		return pipeline.ResultContinue()
	}

	// Never store an answer that was cut while the gateway's own output limit was
	// sent: the key does not hold that limit. This includes an answer cut at the
	// model's maximum, when the limit is that maximum.
	if rc.Billing.OutputLimit > 0 && slices.ContainsFunc(rc.Response.Choices, func(c models.Choice) bool { return c.FinishReason == "length" }) {
		return pipeline.ResultContinue()
	}

	if rc.Response.SchemaMissed {
		return pipeline.ResultContinue()
	}

	// Never store Gemini Grounded Results: the Gemini API terms forbid
	// caching them, and a hit would skip the eval_export marking.
	if u := rc.Response.Usage; u != nil && servertools.GeminiGrounded(u.ServerToolUse) {
		return pipeline.ResultContinue()
	}

	// A cost cap, a run budget, the org's limit for the model, or a fallback
	// adapter's default limit (e.g. Anthropic/Bedrock max_tokens=4096 when the
	// caller set none) can impose an output limit after the key was made. The
	// key is that of the request as sent, so a call without that limit would
	// get an answer that it cut. On Messages a cost cap lowers the limit before
	// the key is made, but a caller's own key does not hold it: only the header
	// tells.
	limited := costCapLowered(rc) ||
		outputLimits(rc.Request) != rc.Metadata[outputLimitsMetadata] ||
		(rc.Flags.FallbackUsed && rc.Metadata[outputLimitsMetadata] == "")
	if limited && !endedOnItsOwn(rc.Response) {
		return pipeline.ResultContinue()
	}

	key, ok := rc.Metadata["cache_key"]
	if !ok || key == "" {
		return pipeline.ResultContinue()
	}

	// ProcessRequest validated the headers before it set the key.
	controls, _ := parseControls(rc)
	ttl := p.resolveTTL(rc, controls)
	resp := withServedOrigin(withCarriage(cacheResponse(rc, rc.Response), rc.ChatRoute, rc.Sent.Get(), rc.TranslationDrops), servedModelFor(rc, rc.Response), rc.Provider)
	p.store.Set(key, resp, ttl)

	// Also store in semantic cache (L2), except for agent traffic,
	// caller-chosen keys, and orgs without semantic opt-in.
	if p.semanticStore != nil && currentFP == "" && rc.Request != nil && fuzzyAllowed(rc, controls) && orgSemanticEnabled(rc) {
		// Store under the partition the lookup used: later plugins (PII
		// remediation, fallback model rewrites) may have changed rc.Request.
		partition := rc.Metadata["cache_semantic_partition"]
		if text := extractLastUserMessage(rc.Request); cache.HasWords(text) && partition != "" {
			p.semanticStore.Set(orgScope(rc), key, text, partition, resp, ttl)
		}
	}

	// Edge cache headers for fresh responses. The ETag covers the entry as
	// stored under key, the one a later conditional request is checked against.
	if p.edgeHandler != nil {
		p.edgeHandler.SetHeaders(rc, "MISS", resp)
	}

	return pipeline.ResultContinue()
}

// costCapLowered reports whether a cost cap lowered the call's output limit.
func costCapLowered(rc *models.RequestContext) bool {
	return slices.ContainsFunc(rc.ResponseHeaders(), func(h models.ResponseHeader) bool {
		return strings.EqualFold(h.Name, agentbudget.HeaderMaxTokensClamped)
	})
}

// outputLimits spells the output limits of req, "" when it has none.
func outputLimits(req *models.ChatCompletionRequest) string {
	if req == nil || req.MaxTokens == nil && req.MaxCompletionTokens == nil {
		return ""
	}
	limits, _ := json.Marshal([]*int{req.MaxTokens, req.MaxCompletionTokens})
	return string(limits)
}

// endedOnItsOwn reports whether no output limit cut resp. Only "stop" says so.
func endedOnItsOwn(resp *models.ChatCompletionResponse) bool {
	return len(resp.Choices) > 0 && !slices.ContainsFunc(resp.Choices, func(c models.Choice) bool {
		return c.FinishReason != "stop"
	})
}

// orgScope returns the cache partition for the request's org (and workspace
// when key_workspace_id is present). Both org_id and workspace_id come from the
// authenticated key's metadata, copied by the auth plugin (priority 20) into
// key_org_id and key_workspace_id. Callers cannot write key_* metadata
// (isBlockedMetadataKey), so this is never caller input. Folding key_workspace_id
// into OrgScope(org + "\x00" + ws) ensures workspaces within the same org never
// share cached responses (T5). A key without an org or workspace lands in
// cache.NoOrgScope.
func orgScope(rc *models.RequestContext) string {
	org := strings.TrimSpace(rc.Metadata[tenant.MetadataKeyOrgID])
	ws := strings.TrimSpace(rc.Metadata["key_workspace_id"])
	if ws != "" {
		return cache.OrgScope(org + "\x00" + ws)
	}
	return cache.OrgScope(org)
}

// resolveTTL returns the TTL for the cache entry.
// Priority: per-request header (clamped) > per-org config > global default.
func (p *Plugin) resolveTTL(rc *models.RequestContext, controls requestControls) time.Duration {
	// 1. Per-request TTL override (x-agentcc-cache-ttl), clamped.
	if controls.hasTTL {
		return controls.ttl
	}
	// 2. Per-org TTL override (from org config).
	if v, ok := rc.Metadata["org_cache_ttl"]; ok {
		if d, err := time.ParseDuration(v); err == nil && d > 0 {
			return d
		}
	}
	return p.defaultTTL
}

// extractLastUserMessage gets the last user message text for the text match.
func extractLastUserMessage(req *models.ChatCompletionRequest) string {
	if req == nil || len(req.Messages) == 0 {
		return ""
	}
	// Walk backwards to find the last user message.
	for i := len(req.Messages) - 1; i >= 0; i-- {
		msg := req.Messages[i]
		if msg.Role != "user" {
			continue
		}
		// Extract concatenated text across plain strings and multipart content arrays.
		if text := models.ExtractContentParts(msg.Content).Text; text != "" {
			return text
		}
		// Fallback: use raw string representation.
		return string(msg.Content)
	}
	return ""
}

// cacheNamespace is the x-agentcc-cache-namespace of the request, or "default".
func cacheNamespace(rc *models.RequestContext) string {
	ns := rc.Metadata["cache_namespace"]
	if ns == "" {
		ns = "default"
	}
	if rc.Metadata[completionSuffixMetadata] != "" {
		// A native completion's suffix is the last user message of
		// rc.Request: its own partition keeps it from matching a chat
		// request with the same two user messages. No header value holds
		// a NUL byte, so no client-chosen namespace can name it.
		ns += "\x00completion_suffix"
	}
	if rc.Metadata[completionDefaultLimitMetadata] != "" {
		ns += "\x00completion_default_limit"
	}
	return ns
}

// completionSuffixMetadata marks a native /v1/completions request with a
// suffix (set by the handler; the HTTP metadata parser reserves the cache_
// prefix, so callers cannot forge it).
const completionSuffixMetadata = "cache_native_suffix"

// completionDefaultLimitMetadata marks, in the same way, a native
// /v1/completions request without max_tokens. The provider's default for that
// endpoint can be a few tokens, where chat has none.
const completionDefaultLimitMetadata = "cache_native_default_limit"

// onlyProviderMetadata marks, in the same way, a request that names its model as
// "<provider>/<model>" when the bare name goes to that provider and to no other.
const onlyProviderMetadata = "cache_only_provider"

// keyPoliciesMetadata holds the key-policy fingerprint the request's cache key
// was built with.
const keyPoliciesMetadata = "cache_key_policies"

// cacheInitializedMetadata is set only after this plugin accepts a request
// for caching. The HTTP metadata parser reserves the cache_ prefix, so callers
// cannot forge this marker. Reset it on every request invocation, including
// early exits; RequestContext.Release also clears metadata before pool reuse.
const cacheInitializedMetadata = "cache_request_initialized"

// cacheFallbackMetadata records the fallback model a lookup's key was built
// for, so a response served by another one is not stored under that key.
const cacheFallbackMetadata = "cache_fallback_model"

// outputLimitsMetadata holds the output limits the request had when its key was
// built.
const outputLimitsMetadata = "cache_output_limits"

func clearEdgeCacheMetadata(rc *models.RequestContext) {
	for _, key := range []string{
		"edge_cache", "edge_cache_control", "edge_cache_vary", "edge_cache_etag",
	} {
		delete(rc.Metadata, key)
	}
}

func clearCacheMetadata(rc *models.RequestContext) {
	for _, key := range []string{
		"cache_key", keyPoliciesMetadata, cacheInitializedMetadata, cacheFallbackMetadata,
		"cache_semantic_partition", "cache_similarity", "cache_status", outputLimitsMetadata,
	} {
		delete(rc.Metadata, key)
	}
	clearEdgeCacheMetadata(rc)
}

func skipKeyPolicyCache(rc *models.RequestContext) {
	clearCacheMetadata(rc)
	rc.Metadata["cache_status"] = "skip_key_policy"
	// edge_* output metadata is not reserved by every input path. Overwrite
	// forged public headers as well as suppressing our own edge cache headers.
	rc.Metadata["edge_cache"] = "SKIP"
	rc.Metadata["edge_cache_control"] = "no-store"
}

// keyPolicyCacheState returns the policy identity and whether caching must be
// bypassed. Matching alone is sufficient, even for Monitor or disabled checks:
// neither identical input nor a configuration fingerprint proves that skipping
// admission (which can read context or call a webhook) is safe.
//
// A key is selected if either the guardrails' revision for the request
// (keyPolicies) or the store's current config selects it: the first is what
// the request's checks run from, the second also refuses a policy added
// since that revision was published.
func (p *Plugin) keyPolicyCacheState(rc *models.RequestContext) (string, bool) {
	if p.keyPolicies != nil && p.keyPolicies.SelectsKeyPolicies(rc) {
		return "", true
	}
	if p.tenantStore == nil {
		return "", false
	}
	orgCfg := p.tenantStore.Get(rc.Metadata["org_id"])
	if orgCfg == nil || orgCfg.Guardrails == nil {
		return "", false
	}
	keyID := rc.Metadata["auth_key_id"]
	// No guessed engine default: selected policies are never cached, so this
	// identity is defensive only, not a claim that their checks are replayable.
	fp, cacheable := orgCfg.Guardrails.KeyPolicyCacheFingerprint(keyID, 0)
	return fp, !cacheable || len(orgCfg.Guardrails.KeyPoliciesFor(keyID)) > 0
}

// namespaceWithKeyPolicies partitions the namespace by the key-policy
// fingerprint. A key with no key policies keeps the plain namespace, so its
// entries (and every entry stored before key policies existed) stay where
// they were.
func namespaceWithKeyPolicies(ns, fp string) string {
	if fp == "" {
		return ns
	}
	// HTTP header values cannot carry a NUL byte, so no client-chosen
	// x-agentcc-cache-namespace can name a key-policy partition.
	return ns + "\x00key_policies=" + fp
}

// routing is what decides who answers a request, and how, without being in the
// request body: the gateway takes the caller's routing fields out of it
// (reqopts.Parse) and the provider out of the model name, and a lock, a rule and
// the fallback policy never were in it.
// TestCacheKeyDecidesEveryRoutingOption says why the other options are left out.
type routing struct {
	// The model as the caller named it, when the provider gets another name:
	// "a/m" and "b/m" are both sent as m, to different providers. Empty for
	// "a/m" when a is the only provider of m, so that it is one request with m.
	NamedModel     string
	LockedProvider string
	// Chosen by a conditional route, which can match on a label, or by the
	// header that names the provider of a key sent with the request.
	ChosenProvider string
	Provider       *models.ProviderPrefs
	Models         []string
	FallbackPolicy *models.RequestFallbackPolicy
	// OpenRouter gets these three on the caller's own key (openai.EmitBYOK).
	Route      string
	Plugins    json.RawMessage
	Transforms json.RawMessage
	// Effort or thinking level from a translated Messages request, kept so
	// requests with different effort levels never share a cached fallback entry.
	MessagesEffort string
}

// namespaceWithRouting partitions the namespace by the request's routing. A
// request without any keeps the plain namespace. The provider is in it only
// when the caller or a rule chose it: load balancing between providers must not
// cost a hit.
func namespaceWithRouting(ns string, rc *models.RequestContext) string {
	r := routing{
		Provider:       rc.Routing.Provider,
		Models:         append([]string(nil), rc.Routing.Models...),
		FallbackPolicy: rc.Routing.FallbackPolicy,
		Route:          rc.Routing.Route,
		Plugins:        rc.Routing.Plugins,
		Transforms:     rc.Routing.Transforms,
	}
	// From the metadata, which callers cannot set: a queued job that another
	// replica runs has the lock only there.
	if rc.Metadata["provider_locked"] == "true" {
		r.LockedProvider = rc.Metadata["provider_lock_target"]
	}
	sentKey := rc.Metadata["key_auth_platform_byok"] == "true" && rc.Metadata["org_provider"] == "true"
	if rc.Metadata["routing_rule"] != "" || sentKey {
		r.ChosenProvider = rc.Provider
	}
	if rc.Request != nil && rc.Model != rc.Request.Model && rc.Metadata[onlyProviderMetadata] == "" {
		r.NamedModel = rc.Model
	}
	if effort := rc.Metadata["messages_effort"]; effort != "" && !isCallerMetadataKey(rc, "messages_effort") {
		r.MessagesEffort = effort
	}
	if r.Provider != nil && reflect.ValueOf(*r.Provider).IsZero() {
		r.Provider = nil // "provider": {} asks for nothing
	}
	if reflect.ValueOf(r).IsZero() {
		return ns
	}
	fields, _ := json.Marshal(r) // strings, booleans, numbers and JSON that parsed
	// As in namespaceWithKeyPolicies, no client-chosen namespace holds a NUL.
	return ns + "\x00routing=" + string(fields)
}

// semanticPartition scopes semantic cache entries. Only the last user
// message's text is compared by cache.TextToken; everything else must match
// exactly. The partition is the exact-match cache key (namespace, model, every
// message and every option) of the request with that compared text replaced by
// a placeholder: other instructions, earlier turns, further content parts
// (images, extra text), where the text sits among them, the speaker name,
// tools or any setting that differs never share an entry. scope is the org
// partition, as in BuildCacheKey, and the store partitions by it too.
func semanticPartition(scope, namespace string, req *models.ChatCompletionRequest) string {
	ctx := *req
	ctx.Messages = append([]models.Message(nil), req.Messages...)
	for i := len(ctx.Messages) - 1; i >= 0; i-- {
		if ctx.Messages[i].Role == "user" {
			ctx.Messages[i].Content = withoutComparedText(ctx.Messages[i].Content)
			break
		}
	}
	return req.Model + "|ctx=" + BuildCacheKey(scope, namespace, &ctx)
}

// withoutComparedText replaces in a user message's content the text that
// extractLastUserMessage returns with a placeholder, keeping every other
// part and the position of that text among them. It picks the same branch
// (string, parts, raw) as extractLastUserMessage.
func withoutComparedText(content json.RawMessage) json.RawMessage {
	var s string
	if json.Unmarshal(content, &s) == nil {
		return json.RawMessage(`""`)
	}
	var typed []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	}
	var parts []json.RawMessage
	if json.Unmarshal(content, &typed) == nil && json.Unmarshal(content, &parts) == nil {
		changed := false
		for i, tp := range typed {
			// ExtractContentParts concatenates bare string items and all three
			// visible text shapes; replace every one in lockstep.
			if tp.Type == "" {
				var bare string
				if json.Unmarshal(parts[i], &bare) == nil && bare != "" {
					parts[i] = json.RawMessage(`true`)
					changed = true
				}
				continue
			}
			if (tp.Type != "text" && tp.Type != "input_text" && tp.Type != "output_text") || tp.Text == "" {
				continue
			}
			var fields map[string]json.RawMessage
			if json.Unmarshal(parts[i], &fields) != nil {
				continue
			}
			fields["text"] = json.RawMessage(`true`)
			parts[i], _ = json.Marshal(fields)
			changed = true
		}
		if changed {
			b, _ := json.Marshal(parts)
			return b
		}
	}
	// extractLastUserMessage returns the raw content: keep all of it.
	return content
}

// labelFields are the request fields left out of the cache key. They say how
// the answer is sent (stream, stream_options) or name the caller or the call
// (the others). None changes the answer of a given provider. A conditional
// route can choose the provider by them; the provider it chose is in the key
// (namespaceWithRouting). Every other field is in the key, one the gateway does
// not know included: a needless miss costs one provider call, a needless hit
// gives a caller the answer to another request. service_tier is a label only with
// a value that asks for nothing (BuildCacheKey).
var labelFields = [...]string{
	"stream", "stream_options", "user", "metadata", "safety_identifier", "prompt_cache_key",
	"trace_id", "request_id", "x_request_id", "conversation_id", "trace", "tags", "caller_ref", "litellm_metadata",
	// Whether the provider keeps the answer, or the prompt in its own cache.
	"store", "prompt_cache_retention",
}

// BuildCacheKey generates the route-neutral base key: a hash of the canonical
// chat request less labelFields. Without logprobs, a legacy completion whose
// prompt maps to the same user message can reuse a chat entry in the same org
// and namespace. Each handler renders its own wire format. ProcessRequest
// qualifies this base (or a custom key) with a versioned route/option partition
// when logprobs are requested; unrequested logprobs are stripped at the cache
// boundary.
//
// It returns "" for a request that does not marshal, which must not be cached:
// all such requests would share a key.
//
// scope is the tenant partition from cache.OrgScope and is hashed first. Its
// tokens are fixed-format and contain no separator, and the namespace carries
// its length, so no namespace, model or message content can make one org's key
// equal another's.
//
// The hash is SHA-256 truncated to 128 bits, rendered as 32 hex digits (the
// shape vector stores such as Qdrant accept as a point id). It used to be
// FNV-1a, which is fast but not collision-resistant against a caller who
// chooses the input; with the key as the tenant boundary that matters.
func BuildCacheKey(scope, namespace string, req *models.ChatCompletionRequest) string {
	// The type drops MarshalJSON, which would decode and encode the whole
	// request again to merge Extra: Extra is hashed on its own below.
	type typedFields models.ChatCompletionRequest
	typed := typedFields(*req)
	typed.Stream, typed.StreamOptions, typed.User = false, nil, ""
	if typed.ServiceTier == "auto" || typed.ServiceTier == "default" {
		typed.ServiceTier = "" // what a provider does without the field
	}
	fields, err := json.Marshal(&typed)
	if err != nil {
		return ""
	}

	h := sha256.New()
	// v5 keys cover the whole request; v4 and older ones only a list of fields.
	fmt.Fprintf(h, "v5|%s|%d|%s|", scope, len(namespace), namespace)
	h.Write(fields)
	// The schema of a translated request can have been left out for the answer that
	// is stored: a chat client with the same schema must not get that one.
	if req.TranslatedFrom != "" && !models.SameFormat(req.ResponseFormat, req.FormatBefore) {
		before, err := json.Marshal(req.FormatBefore)
		if err != nil {
			return ""
		}
		fmt.Fprintf(h, "|translated=%s|", before)
	}
	// Messages calls to Gemini 3 text models omit thought summaries upstream, so
	// a chat caller requesting reasoning_effort must not get their cached answer.
	if req.TranslatedFrom == "anthropic" && anthropictrans.IsGemini3TextModel(req.Model) &&
		len(bytes.TrimSpace(req.Extra["reasoning_effort"])) > 0 {
		fmt.Fprint(h, "|gemini3_no_thoughts|")
	}

	extra := maps.Clone(req.Extra)
	for _, name := range labelFields {
		delete(extra, name)
	}
	if len(extra) > 0 {
		// A map marshals in key order.
		raw, err := json.Marshal(extra)
		if err != nil {
			return ""
		}
		h.Write(raw)
	}
	return hex.EncodeToString(h.Sum(nil)[:16])
}

func orgSemanticEnabled(rc *models.RequestContext) bool {
	if rc == nil {
		return true
	}
	if strings.EqualFold(rc.Metadata["cache_exact_only"], "true") {
		return false
	}
	if v, ok := rc.Metadata["org_cache_semantic_enabled"]; ok {
		return v == "true"
	}
	return true
}
