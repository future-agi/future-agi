package cache

import (
	"crypto/sha256"
	"encoding/hex"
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

// edgeETag derives a strong quoted ETag from an internal cache key using a
// domain-separated hash so the raw cache key is never exposed in headers.
func edgeETag(cacheKey string) string {
	sum := sha256.Sum256([]byte("agentcc-edge-etag:v1:" + cacheKey))
	return `"` + hex.EncodeToString(sum[:16]) + `"`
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

	// Check opt-in requirement.
	if e.requireOptIn {
		if rc.Metadata["edge_cache_opt_in"] != "true" {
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
	if v, ok := rc.Metadata["edge_worker_version"]; ok && v != EdgeWorkerVersion {
		return false
	}
	if rc.Metadata["edge_region"] != "" && rc.Metadata["edge_worker_version"] != EdgeWorkerVersion {
		return false
	}

	return true
}

// SetHeaders sets edge cache-related metadata on the RequestContext.
// These are read by the handler to set HTTP response headers.
func (e *EdgeCacheHandler) SetHeaders(rc *models.RequestContext, cacheStatus string) {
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

	// ETag derived from cache key via a separate hash so the raw key is never exposed.
	if cacheKey, ok := rc.Metadata["cache_key"]; ok && cacheKey != "" {
		rc.SetMetadata("edge_cache_etag", edgeETag(cacheKey))
	}
}

// CheckConditional checks If-None-Match against the derived ETag for 304 responses.
// Returns true if the conditional matches (caller should return 304).
func (e *EdgeCacheHandler) CheckConditional(rc *models.RequestContext, ifNoneMatch string) bool {
	if !e.enabled || ifNoneMatch == "" {
		return false
	}
	if v, ok := rc.Metadata["edge_worker_version"]; ok && v != EdgeWorkerVersion {
		return false
	}
	if rc.Metadata["edge_region"] != "" && rc.Metadata["edge_worker_version"] != EdgeWorkerVersion {
		return false
	}
	cacheKey, ok := rc.Metadata["cache_key"]
	if !ok || cacheKey == "" {
		return false
	}
	wantQuoted := edgeETag(cacheKey)
	wantRaw := strings.Trim(wantQuoted, `"`)
	for _, part := range strings.Split(ifNoneMatch, ",") {
		tag := strings.TrimSpace(part)
		if tag == wantQuoted || tag == wantRaw {
			return true
		}
	}
	return false
}
