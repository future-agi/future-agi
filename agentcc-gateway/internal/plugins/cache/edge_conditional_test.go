package cache

import (
	"context"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestEdgeConditionalRespectsForceRefreshAndEligibility(t *testing.T) {
	p, _ := newTestPlugin()
	p.SetEdgeHandler(NewEdgeCacheHandler(config.CacheEdgeConfig{
		Enabled:         true,
		DefaultTTL:      120,
		CacheableModels: []string{"gpt-4o"},
	}))

	// Prime an eligible request and capture its org-scoped ETag.
	primeRC := models.AcquireRequestContext()
	defer primeRC.Release()
	primeRC.Metadata[tenant.MetadataKeyOrgID] = orgA
	primeRC.Model = "gpt-4o"
	primeRC.Request = makeReq("gpt-4o", "hello")
	p.ProcessRequest(context.Background(), primeRC)
	primeRC.Response = makeResp("resp-1")
	p.ProcessResponse(context.Background(), primeRC)

	etag := primeRC.Metadata["edge_cache_etag"]
	if etag == "" {
		t.Fatal("expected edge_cache_etag after storing eligible response")
	}

	// Matching conditional request for the same org returns a short-circuit hit with headers.
	hitRC := models.AcquireRequestContext()
	defer hitRC.Release()
	hitRC.Metadata[tenant.MetadataKeyOrgID] = orgA
	hitRC.Metadata["if_none_match"] = etag
	hitRC.Model = "gpt-4o"
	hitRC.Request = makeReq("gpt-4o", "hello")
	res := p.ProcessRequest(context.Background(), hitRC)
	if res.Action != pipeline.ShortCircuit || !hitRC.Flags.CacheHit {
		t.Fatalf("expected ShortCircuit conditional hit, got action=%v cacheHit=%v", res.Action, hitRC.Flags.CacheHit)
	}
	if hitRC.Metadata["cache_status"] != "hit_conditional" {
		t.Fatalf("cache_status = %q, want hit_conditional", hitRC.Metadata["cache_status"])
	}
	if hitRC.Metadata["edge_cache_control"] != "public, max-age=120" {
		t.Fatalf("edge_cache_control = %q, want public, max-age=120", hitRC.Metadata["edge_cache_control"])
	}
	if hitRC.Metadata["edge_cache_etag"] != etag {
		t.Fatalf("edge_cache_etag = %q, want %q", hitRC.Metadata["edge_cache_etag"], etag)
	}
	if hitRC.Metadata["edge_cache_vary"] != "Authorization" {
		t.Fatalf("edge_cache_vary = %q, want Authorization", hitRC.Metadata["edge_cache_vary"])
	}

	// Different org sending Org A's ETag must not get a conditional hit.
	otherOrgRC := models.AcquireRequestContext()
	defer otherOrgRC.Release()
	otherOrgRC.Metadata[tenant.MetadataKeyOrgID] = orgB
	otherOrgRC.Metadata["if_none_match"] = etag
	otherOrgRC.Model = "gpt-4o"
	otherOrgRC.Request = makeReq("gpt-4o", "hello")
	if res := p.ProcessRequest(context.Background(), otherOrgRC); res.Action != pipeline.Continue || otherOrgRC.Flags.CacheHit {
		t.Fatalf("other org got conditional hit: action=%v status=%q", res.Action, otherOrgRC.Metadata["cache_status"])
	}

	// Force-refresh and no-cache (including mixed case) must bypass conditional hits.
	for _, tc := range []struct {
		name string
		key  string
		val  string
	}{
		{"force_refresh", "cache_force_refresh", "true"},
		{"no_cache", "cache_control", "no-cache"},
		{"no_cache_mixed_case", "cache_control", "No-Cache"},
		{"no_store_upper", "cache_control", "NO-STORE"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata[tenant.MetadataKeyOrgID] = orgA
			rc.Metadata["if_none_match"] = etag
			rc.Metadata[tc.key] = tc.val
			rc.Model = "gpt-4o"
			rc.Request = makeReq("gpt-4o", "hello")
			if res := p.ProcessRequest(context.Background(), rc); res.Action != pipeline.Continue || rc.Flags.CacheHit {
				t.Fatalf("%s unexpectedly returned conditional hit: action=%v status=%q", tc.name, res.Action, rc.Metadata["cache_status"])
			}
		})
	}

	// Ineligible model must not return a conditional hit even with a matching cache key.
	ineligibleRC := models.AcquireRequestContext()
	defer ineligibleRC.Release()
	ineligibleRC.Metadata[tenant.MetadataKeyOrgID] = orgA
	ineligibleRC.Model = "gpt-4o-mini"
	ineligibleRC.Request = makeReq("gpt-4o-mini", "hello")
	ineligibleKey := BuildCacheKey(orgScope(ineligibleRC), "default", ineligibleRC.Request)
	ineligibleRC.Metadata["if_none_match"] = `"` + ineligibleKey + `"`
	if res := p.ProcessRequest(context.Background(), ineligibleRC); res.Action != pipeline.Continue || ineligibleRC.Flags.CacheHit {
		t.Fatalf("ineligible model got conditional hit: action=%v status=%q", res.Action, ineligibleRC.Metadata["cache_status"])
	}
}

func TestEdgeConditionalRequiresStoredEntry(t *testing.T) {
	p := NewFromStore(cache.NewStore(1), 5*time.Minute)
	p.SetEdgeHandler(NewEdgeCacheHandler(config.CacheEdgeConfig{
		Enabled:    true,
		DefaultTTL: 120,
	}))

	// 1. An unstored key (e.g. blocked before storage) must not return hit_conditional.
	unprimedRC := models.AcquireRequestContext()
	defer unprimedRC.Release()
	unprimedRC.Metadata[tenant.MetadataKeyOrgID] = orgA
	unprimedRC.Model = "gpt-4o"
	unprimedRC.Request = makeReq("gpt-4o", "never stored")
	unprimedKey := BuildCacheKey(orgScope(unprimedRC), "default", unprimedRC.Request)
	unprimedRC.Metadata["if_none_match"] = `"` + unprimedKey + `"`
	if res := p.ProcessRequest(context.Background(), unprimedRC); res.Action != pipeline.Continue || unprimedRC.Flags.CacheHit {
		t.Fatalf("unstored key got conditional hit: action=%v status=%q", res.Action, unprimedRC.Metadata["cache_status"])
	}

	// 2. Prime entry 1, then evict it by priming entry 2 in the 1-slot store.
	rc1 := models.AcquireRequestContext()
	defer rc1.Release()
	rc1.Metadata[tenant.MetadataKeyOrgID] = orgA
	rc1.Model = "gpt-4o"
	rc1.Request = makeReq("gpt-4o", "prompt-1")
	p.ProcessRequest(context.Background(), rc1)
	rc1.Response = makeResp("resp-1")
	p.ProcessResponse(context.Background(), rc1)
	etag1 := rc1.Metadata["edge_cache_etag"]
	if etag1 == "" {
		t.Fatal("expected edge_cache_etag for prompt-1")
	}

	rc2 := models.AcquireRequestContext()
	defer rc2.Release()
	rc2.Metadata[tenant.MetadataKeyOrgID] = orgA
	rc2.Model = "gpt-4o"
	rc2.Request = makeReq("gpt-4o", "prompt-2")
	p.ProcessRequest(context.Background(), rc2)
	rc2.Response = makeResp("resp-2")
	p.ProcessResponse(context.Background(), rc2)

	// Evicted entry 1 must miss conditional validation even with its prior ETag.
	evictedRC := models.AcquireRequestContext()
	defer evictedRC.Release()
	evictedRC.Metadata[tenant.MetadataKeyOrgID] = orgA
	evictedRC.Metadata["if_none_match"] = etag1
	evictedRC.Model = "gpt-4o"
	evictedRC.Request = makeReq("gpt-4o", "prompt-1")
	if res := p.ProcessRequest(context.Background(), evictedRC); res.Action != pipeline.Continue || evictedRC.Flags.CacheHit {
		t.Fatalf("evicted key got conditional hit: action=%v status=%q", res.Action, evictedRC.Metadata["cache_status"])
	}
}
