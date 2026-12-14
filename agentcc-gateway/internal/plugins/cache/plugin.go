package cache

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"math"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Plugin is a pipeline plugin that caches non-streaming chat completion responses.
// Supports dual-layer: L1 exact match + L2 semantic similarity.
// Supports pluggable backends via cache.Backend and cache.SemanticBackend interfaces.
type Plugin struct {
	store         cache.Backend
	semanticStore cache.SemanticBackend
	edgeHandler   *EdgeCacheHandler
	defaultTTL    time.Duration
	tenantStore   *tenant.Store // nil-safe; bypasses caching for selected key policies
	keyPolicies   KeyPolicySelection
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

func (p *Plugin) Name() string  { return "cache" }
func (p *Plugin) Priority() int { return 35 } // After auth (20) + RBAC (30), before budget/guardrails/validation/rate-limit. Cache hits skip all heavier plugins.

// IsPostCommit makes the cache a publisher: the engine stores a response only
// after every sequential response-side plugin, the output guardrails and the
// accounting plugins among them, has accepted it, so the next identical
// request is never served a response one of them refused.
func (p *Plugin) IsPostCommit() bool { return true }

// ProcessRequest checks the cache for a hit before the provider call.
func (p *Plugin) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	// Outputs are authoritative, not caller metadata or state from an earlier
	// invocation. In particular, a bypass must leave no key eligible for store.
	clearCacheMetadata(rc)
	fp, bypass := p.keyPolicyCacheState(rc)
	if bypass {
		skipKeyPolicyCache(rc)
		return pipeline.ResultContinue()
	}

	// Per-org cache override: if the org has disabled caching, skip entirely.
	if rc.Metadata["org_cache_disabled"] == "true" {
		rc.Metadata["cache_status"] = "skip_org_disabled"
		return pipeline.ResultContinue()
	}

	// Streaming requests, and handlers whose response cannot be rebuilt from a
	// cached entry, bypass cache.
	if rc.IsStream || rc.Flags.CacheBypass {
		rc.Metadata["cache_status"] = "skip"
		return pipeline.ResultContinue()
	}

	// Cache-Control: no-store skips caching entirely.
	if cc, ok := rc.Metadata["cache_control"]; ok && strings.Contains(strings.ToLower(cc), "no-store") {
		rc.Metadata["cache_status"] = "skip"
		return pipeline.ResultContinue()
	}

	if rc.Request == nil {
		rc.Metadata["cache_status"] = "skip"
		return pipeline.ResultContinue()
	}

	// Build cache key only for requests eligible for both lookup and store.
	rc.Metadata[keyPoliciesMetadata] = fp
	namespace := namespaceWithKeyPolicies(cacheNamespace(rc), fp)
	scope := orgScope(rc)
	key := BuildCacheKey(scope, namespace, rc.Request)
	rc.Metadata["cache_key"] = key
	rc.Metadata[cacheInitializedMetadata] = "true"
	if rc.FallbackModel != "" {
		rc.Metadata[cacheFallbackMetadata] = rc.FallbackModel
	}
	semantic := p.semanticStore != nil && fp == ""
	if semantic {
		// Fixed now so ProcessResponse stores under it even on force-refresh or
		// after later plugins rewrite rc.Request.
		rc.Metadata["cache_semantic_partition"] = semanticPartition(scope, namespace, rc.Request)
	}

	// Force-refresh: skip cache read (including conditional hits) but still write later.
	forceRefresh := rc.Metadata["cache_force_refresh"] == "true"
	noCache := false
	if cc, ok := rc.Metadata["cache_control"]; ok && strings.Contains(strings.ToLower(cc), "no-cache") {
		noCache = true
	}

	if forceRefresh || noCache {
		rc.Metadata["cache_status"] = "miss"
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
	if storedOK && p.edgeHandler != nil && p.edgeHandler.IsEnabled() && rc.Metadata["async_request"] != "true" && p.edgeHandler.IsEligible(rc) {
		if ifNoneMatch, ok := rc.Metadata["if_none_match"]; ok {
			if p.edgeHandler.CheckConditional(rc, ifNoneMatch, stored) {
				resp := restoreCarriage(rc, stored)
				rc.Response = resp
				rc.Flags.CacheHit = true
				rc.Metadata["cache_status"] = "hit_conditional"
				p.edgeHandler.SetHeaders(rc, "HIT", stored)
				return pipeline.ResultShortCircuit(resp)
			}
		}
	}

	// L1: Check exact-match cache.
	if storedOK {
		resp := restoreCarriage(rc, stored)
		rc.Response = resp
		rc.Flags.CacheHit = true
		rc.Metadata["cache_status"] = "hit_exact"

		// Edge cache headers.
		if p.edgeHandler != nil {
			p.edgeHandler.SetHeaders(rc, "HIT", stored)
		}

		return pipeline.ResultShortCircuit(resp)
	}

	// L2: Check semantic cache.
	if semantic {
		text := extractLastUserMessage(rc.Request)
		if text != "" {
			vec := cache.Vectorize(text, p.semanticStore.Dims())
			if result := p.semanticStore.Search(scope, vec, rc.Metadata["cache_semantic_partition"]); result != nil {
				resp := restoreCarriage(rc, result.Response)
				rc.Response = resp
				rc.Flags.CacheHit = true
				rc.Metadata["cache_status"] = "hit_semantic"
				rc.Metadata["cache_similarity"] = strconv.FormatFloat(result.Similarity, 'f', 4, 64)

				// No ETag: this entry was stored under another request's key,
				// so it must not be revalidated against this request's key.
				if p.edgeHandler != nil {
					p.edgeHandler.SetHeaders(rc, "HIT", nil)
				}

				return pipeline.ResultShortCircuit(resp)
			}
		}
	}

	rc.Metadata["cache_status"] = "miss"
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

	// Skip if already a cache hit, streaming, or no response.
	if rc.Flags.CacheHit || rc.IsStream || rc.Flags.CacheBypass || rc.Response == nil {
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

	key, ok := rc.Metadata["cache_key"]
	if !ok || key == "" {
		return pipeline.ResultContinue()
	}

	// The key was built for the fallback model bound at lookup. When a later
	// check put another fallback in its place, the response is not that
	// model's and is not stored under its key.
	if bound := rc.Metadata[cacheFallbackMetadata]; bound != "" && bound != rc.FallbackModel {
		return pipeline.ResultContinue()
	}

	// Keep the fingerprint guard as well as the selection gate: never store
	// under a policy identity different from the one captured during lookup.
	fp := rc.Metadata[keyPoliciesMetadata]
	if currentFP != fp {
		return pipeline.ResultContinue()
	}

	ttl := p.resolveTTL(rc)
	// Store a copy marked with the attempt's route; rc.Response itself is
	// still to be sent to this caller and must not gain the reserved field.
	stored := withCarriage(rc.Response, rc.ChatRoute)
	p.store.Set(key, stored, ttl)

	// Also store in semantic cache (L2).
	if p.semanticStore != nil && rc.Request != nil && fp == "" {
		text := extractLastUserMessage(rc.Request)
		if text != "" {
			vec := cache.Vectorize(text, p.semanticStore.Dims())
			// Store under the partition the lookup used: later plugins (PII
			// remediation, fallback model rewrites) may have changed rc.Request.
			partition := rc.Metadata["cache_semantic_partition"]
			if partition == "" {
				partition = semanticPartition(orgScope(rc), cacheNamespace(rc), rc.Request)
			}
			p.semanticStore.Set(orgScope(rc), key, vec, partition, stored, ttl)
		}
	}

	// Edge cache headers for fresh responses.
	if p.edgeHandler != nil {
		p.edgeHandler.SetHeaders(rc, "MISS", stored)
	}

	return pipeline.ResultContinue()
}

// orgScope returns the cache partition for the request's org. The org is the
// authenticated key's metadata org_id, which the auth plugin (priority 20, so
// before this one) and Handlers.peekKeyOrgID copy into key_org_id. Callers
// cannot write key_* metadata (isBlockedMetadataKey), so this is never caller
// input. A key without an org lands in cache.NoOrgScope.
func orgScope(rc *models.RequestContext) string {
	return cache.OrgScope(rc.Metadata[tenant.MetadataKeyOrgID])
}

// resolveTTL returns the TTL for the cache entry.
// Priority: per-request header > per-org config > global default.
func (p *Plugin) resolveTTL(rc *models.RequestContext) time.Duration {
	// 1. Per-request TTL override (from x-agentcc-cache-ttl header).
	if v, ok := rc.Metadata["cache_ttl"]; ok {
		const maxSeconds = math.MaxInt64 / uint64(time.Second)
		if seconds, err := strconv.ParseUint(v, 10, 64); err == nil && seconds > 0 && seconds <= maxSeconds {
			return time.Duration(seconds) * time.Second
		}
		if d, err := time.ParseDuration(v); err == nil && d > 0 {
			return d
		}
	}
	// 2. Per-org TTL override (from org config).
	if v, ok := rc.Metadata["org_cache_ttl"]; ok {
		if d, err := time.ParseDuration(v); err == nil && d > 0 {
			return d
		}
	}
	return p.defaultTTL
}

// extractLastUserMessage gets the last user message text for semantic vectorization.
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
		// Content is json.RawMessage — try string first.
		var s string
		if err := json.Unmarshal(msg.Content, &s); err == nil {
			return s
		}
		// Try array of content parts.
		var parts []struct {
			Type string `json:"type"`
			Text string `json:"text"`
		}
		if err := json.Unmarshal(msg.Content, &parts); err == nil {
			for _, part := range parts {
				if part.Type == "text" && part.Text != "" {
					return part.Text
				}
			}
		}
		// Fallback: use raw string representation.
		return string(msg.Content)
	}
	return ""
}

// cacheNamespace is the x-agentcc-cache-namespace of the request, or "default".
func cacheNamespace(rc *models.RequestContext) string {
	if ns := rc.Metadata["cache_namespace"]; ns != "" {
		return ns
	}
	return "default"
}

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
		"cache_semantic_partition", "cache_similarity", "cache_status",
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

// semanticPartition scopes semantic cache entries. Only the last user
// message's text is compared by similarity, so everything else must match
// exactly. The partition is the exact-match cache key (namespace, model, every
// message, and the options that key covers) of the request with that compared
// text replaced by a placeholder: other instructions, earlier turns, further
// content parts (images, extra text), where the text sits among them, the
// speaker name, tools or response_format that differ never share an entry,
// however similar the question.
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
// extractLastUserMessage vectorizes with a placeholder, keeping every other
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
		for i, tp := range typed {
			if tp.Type != "text" || tp.Text == "" {
				continue
			}
			var fields map[string]json.RawMessage
			if json.Unmarshal(parts[i], &fields) != nil {
				break
			}
			// Parts that parse have string text, so the placeholder cannot
			// match a part of another request, an empty text part included.
			fields["text"] = json.RawMessage(`true`)
			parts[i], _ = json.Marshal(fields)
			b, _ := json.Marshal(parts)
			return b
		}
	}
	// extractLastUserMessage vectorizes the raw content: keep all of it.
	return content
}

// BuildCacheKey generates a deterministic cache key from the request.
//
// scope is the tenant partition from cache.OrgScope and is hashed first. Its
// tokens are fixed-format and contain no separator, so no namespace, model or
// message content can make one org's key equal another's.
//
// The hash is SHA-256 truncated to 128 bits, rendered as 32 hex digits (the
// shape vector stores such as Qdrant accept as a point id). It used to be
// FNV-1a, which is fast but not collision-resistant against a caller who
// chooses the input; with the key as the tenant boundary that matters.
func BuildCacheKey(scope, namespace string, req *models.ChatCompletionRequest) string {
	h := sha256.New()
	// v3 keys carry the response-shape settings; older keys do not.
	version := "v3|"
	for _, tool := range req.Tools {
		if tool.IsFunction() && tool.Function.Strict != nil && *tool.Function.Strict {
			// Older translations could populate the cache without enforcing
			// strict, so strict requests keep their own version.
			version = "v4-strict|"
			break
		}
	}
	h.Write([]byte(version))
	h.Write([]byte(scope))
	h.Write([]byte("|"))
	h.Write([]byte(namespace))
	h.Write([]byte("|"))
	h.Write([]byte(req.Model))
	h.Write([]byte("|"))

	// Messages: serialize deterministically.
	msgBytes, _ := json.Marshal(req.Messages)
	h.Write(msgBytes)

	// Include parameters that affect output — direct byte writes, no fmt.Fprintf.
	// Content-only settings the Responses route omits (stop, penalties,
	// logit_bias) stay out of the key by design (see route_drops.go); the
	// settings below decide which fields the response body has at all.
	if req.Temperature != nil {
		h.Write([]byte("|t="))
		h.Write([]byte(strconv.FormatFloat(float64(*req.Temperature), 'g', -1, 32)))
	}
	if req.TopP != nil {
		h.Write([]byte("|p="))
		h.Write([]byte(strconv.FormatFloat(float64(*req.TopP), 'g', -1, 32)))
	}
	if req.N != nil {
		h.Write([]byte("|n="))
		h.Write([]byte(strconv.Itoa(*req.N)))
	}
	if req.MaxTokens != nil {
		h.Write([]byte("|m="))
		h.Write([]byte(strconv.Itoa(*req.MaxTokens)))
	}
	if req.MaxCompletionTokens != nil {
		h.Write([]byte("|mc="))
		h.Write([]byte(strconv.Itoa(*req.MaxCompletionTokens)))
	}
	if len(req.Tools) > 0 {
		toolBytes, _ := json.Marshal(req.Tools)
		h.Write([]byte("|tools="))
		h.Write(toolBytes)
	}
	if req.ToolChoice != nil {
		h.Write([]byte("|tool_choice="))
		h.Write(req.ToolChoice)
	}
	if req.ParallelToolCalls != nil {
		h.Write([]byte("|parallel_tool_calls="))
		h.Write([]byte(strconv.FormatBool(*req.ParallelToolCalls)))
	}
	if req.ResponseFormat != nil {
		responseFormatBytes, _ := json.Marshal(req.ResponseFormat)
		h.Write([]byte("|response_format="))
		h.Write(responseFormatBytes)
	}
	if req.Seed != nil {
		h.Write([]byte("|seed="))
		h.Write([]byte(strconv.Itoa(*req.Seed)))
	}
	if req.Logprobs != nil {
		h.Write([]byte("|logprobs="))
		h.Write([]byte(strconv.FormatBool(*req.Logprobs)))
	}
	if req.TopLogprobs != nil {
		h.Write([]byte("|top_logprobs="))
		h.Write([]byte(strconv.Itoa(*req.TopLogprobs)))
	}
	if len(req.Modalities) > 0 {
		modalitiesBytes, _ := json.Marshal(req.Modalities)
		h.Write([]byte("|modalities="))
		h.Write(modalitiesBytes)
	}
	if req.Audio != nil {
		audioBytes, _ := json.Marshal(req.Audio)
		h.Write([]byte("|audio="))
		h.Write(audioBytes)
	}

	return hex.EncodeToString(h.Sum(nil)[:16])
}
