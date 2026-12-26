package cache

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// EdgeWorkerVersion is the generated edge worker schema version required for
// edge caching and conditional revalidation.
const EdgeWorkerVersion = "2"

// EdgeCacheVary is the Vary header emitted on edge-cacheable responses so shared
// caches key by every credential header accepted by the gateway.
const EdgeCacheVary = "Authorization, x-api-key, x-goog-api-key"

// edgeETag derives a strong quoted ETag from an internal cache key and the
// entry stored under it, using a domain-separated hash so the raw cache key is
// never exposed in headers. Hashing the stored entry means a refill under the
// same key (force-refresh, no-cache, expiry) changes the ETag, so a worker's
// older body no longer revalidates. It returns "" when there is no entry.
func edgeETag(cacheKey string, entry *models.ChatCompletionResponse) string {
	if cacheKey == "" || entry == nil {
		return ""
	}
	body, err := json.Marshal(entry)
	if err != nil {
		return ""
	}
	h := sha256.New()
	h.Write([]byte("agentcc-edge-etag:v2:"))
	h.Write([]byte(cacheKey))
	h.Write([]byte{0})
	h.Write(body)
	return `"` + hex.EncodeToString(h.Sum(nil)[:16]) + `"`
}

// EdgeCacheHandler adds HTTP cache-control headers for CDN edge caching.
type EdgeCacheHandler struct {
	enabled         bool
	defaultTTL      int // seconds
	maxSize         int // max response size in bytes
	cacheableModels map[string]bool
	requireOptIn    bool
}

// NewEdgeCacheHandler creates an edge cache handler from config.
func NewEdgeCacheHandler(cfg config.CacheEdgeConfig) *EdgeCacheHandler {
	models := make(map[string]bool, len(cfg.CacheableModels))
	for _, m := range cfg.CacheableModels {
		models[m] = true
	}
	ttl := cfg.DefaultTTL
	if ttl <= 0 {
		ttl = 300 // 5 minutes default
	}
	maxSize := cfg.MaxSize
	if maxSize <= 0 {
		maxSize = 65536 // 64KB default
	}
	return &EdgeCacheHandler{
		enabled:         cfg.Enabled,
		defaultTTL:      ttl,
		maxSize:         maxSize,
		cacheableModels: models,
		requireOptIn:    cfg.RequireOptIn,
	}
}

// IsEnabled returns whether edge caching is configured.
func (e *EdgeCacheHandler) IsEnabled() bool {
	return e != nil && e.enabled
}

// IsEligible checks if a request/response pair is eligible for edge caching.
func (e *EdgeCacheHandler) IsEligible(rc *models.RequestContext) bool {
	if !e.enabled {
		return false
	}

	// Streaming responses are not cacheable at edge.
	if rc.IsStream {
		return false
	}

	// Check opt-in requirement. Caller-supplied metadata must not satisfy opt-in.
	if e.requireOptIn {
		if rc.Metadata["edge_cache_opt_in"] != "true" || isCallerMetadataKey(rc, "edge_cache_opt_in") {
			return false
		}
	}

	// Check model allowlist.
	if len(e.cacheableModels) > 0 {
		if !e.cacheableModels[rc.Model] && !e.cacheableModels[rc.ResolvedModel] {
			return false
		}
	}

	// Pre-v2 edge workers (x-agentcc-edge-region without the current version marker)
	// or unrecognized worker versions use legacy keys and are not eligible for edge
	// caching or conditional revalidation until regenerated and redeployed.
	if v, ok := rc.Metadata["edge_cache_worker_version"]; ok && v != EdgeWorkerVersion {
		return false
	}
	if rc.Metadata["edge_cache_region"] != "" && rc.Metadata["edge_cache_worker_version"] != EdgeWorkerVersion {
		return false
	}

	return true
}

// SetHeaders sets edge cache-related metadata on the RequestContext.
// These are read by the handler to set HTTP response headers. entry is the
// response as stored under rc's exact cache key; the ETag is derived from it.
// Pass nil when the response did not come from that key (a semantic hit) so no
// ETag is emitted and the response is never revalidated against the key.
func (e *EdgeCacheHandler) SetHeaders(rc *models.RequestContext, cacheStatus string, entry *models.ChatCompletionResponse) {
	if !e.enabled {
		return
	}

	if !e.IsEligible(rc) {
		rc.SetMetadata("edge_cache", "SKIP")
		rc.SetMetadata("edge_cache_control", "no-store")
		return
	}

	rc.SetMetadata("edge_cache", cacheStatus)
	rc.SetMetadata("edge_cache_control", "public, max-age="+strconv.Itoa(e.defaultTTL))
	rc.SetMetadata("edge_cache_vary", EdgeCacheVary)

	// ETag derived from the cache key and stored entry via a separate hash so
	// the raw key is never exposed.
	if etag := edgeETag(rc.Metadata["cache_key"], entry); etag != "" {
		rc.SetMetadata("edge_cache_etag", etag)
	}
}

// CheckConditional checks If-None-Match against the ETag derived from the
// entry currently stored under rc's cache key, for 304 responses.
// Returns true if the conditional matches (caller should return 304).
func (e *EdgeCacheHandler) CheckConditional(rc *models.RequestContext, ifNoneMatch string, entry *models.ChatCompletionResponse) bool {
	if !e.enabled || ifNoneMatch == "" || !e.IsEligible(rc) {
		return false
	}
	if v, ok := rc.Metadata["edge_cache_worker_version"]; ok && v != EdgeWorkerVersion {
		return false
	}
	if rc.Metadata["edge_cache_region"] != "" && rc.Metadata["edge_cache_worker_version"] != EdgeWorkerVersion {
		return false
	}
	cacheKey, ok := rc.Metadata["cache_key"]
	if !ok || cacheKey == "" {
		return false
	}
	wantQuoted := edgeETag(cacheKey, entry)
	if wantQuoted == "" {
		return false
	}
	wantRaw := strings.Trim(wantQuoted, `"`)
	for _, part := range strings.Split(ifNoneMatch, ",") {
		tag := strings.TrimSpace(part)
		if tag == wantQuoted || tag == wantRaw {
			return true
		}
	}
	return false
}

func isCallerMetadataKey(rc *models.RequestContext, key string) bool {
	for _, k := range rc.CustomMetadataKeys {
		if strings.EqualFold(k, key) {
			return true
		}
	}
	return false
}
