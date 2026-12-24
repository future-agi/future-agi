package cache

import (
	"context"
	"errors"
	"strings"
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

	// Prime an eligible request and capture its org-scoped derived ETag.
	primeRC := models.AcquireRequestContext()
	defer primeRC.Release()
	primeRC.Metadata[tenant.MetadataKeyOrgID] = orgA
	primeRC.Model = "gpt-4o"
	primeRC.Request = makeReq("gpt-4o", "hello")
	p.ProcessRequest(context.Background(), primeRC)
	primeRC.Response = makeResp("resp-1")
	p.ProcessResponse(context.Background(), primeRC)

	rawKey := primeRC.Metadata["cache_key"]
	etag := primeRC.Metadata["edge_cache_etag"]
	if etag == "" {
		t.Fatal("expected edge_cache_etag after storing eligible response")
	}
	if etag == `"`+rawKey+`"` || strings.Contains(etag, rawKey) {
		t.Fatalf("edge_cache_etag %q exposes internal cache_key %q", etag, rawKey)
	}

	// Raw internal cache key must not satisfy conditional matching.
	rawKeyRC := models.AcquireRequestContext()
	defer rawKeyRC.Release()
	rawKeyRC.Metadata[tenant.MetadataKeyOrgID] = orgA
	rawKeyRC.Metadata["if_none_match"] = `"` + rawKey + `"`
	rawKeyRC.Model = "gpt-4o"
	rawKeyRC.Request = makeReq("gpt-4o", "hello")
	p.ProcessRequest(context.Background(), rawKeyRC)
	if rawKeyRC.Metadata["cache_status"] == "hit_conditional" {
		t.Fatal("raw internal cache key unexpectedly matched CheckConditional")
	}

	// Matching conditional request for the same org loads the stored response
	// so post-plugins (including output guardrails) can inspect it.
	hitRC := models.AcquireRequestContext()
	defer hitRC.Release()
	hitRC.Metadata[tenant.MetadataKeyOrgID] = orgA
	hitRC.Metadata["if_none_match"] = etag
	hitRC.Metadata["edge_cache_worker_version"] = EdgeWorkerVersion
	hitRC.Model = "gpt-4o"
	hitRC.Request = makeReq("gpt-4o", "hello")
	res := p.ProcessRequest(context.Background(), hitRC)
	if res.Action != pipeline.ShortCircuit || !hitRC.Flags.CacheHit {
		t.Fatalf("expected ShortCircuit conditional hit, got action=%v cacheHit=%v", res.Action, hitRC.Flags.CacheHit)
	}
	if hitRC.Response == nil || hitRC.Response.ID != "resp-1" || res.Response == nil || res.Response.ID != "resp-1" {
		t.Fatalf("conditional hit must load stored entry into rc.Response, got rc=%v res=%v", hitRC.Response, res.Response)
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
	if hitRC.Metadata["edge_cache_vary"] != EdgeCacheVary {
		t.Fatalf("edge_cache_vary = %q, want %q", hitRC.Metadata["edge_cache_vary"], EdgeCacheVary)
	}

	// A caller's own dimensions of these names are not the server's markers:
	// the current worker's revalidation still gets its conditional hit.
	ownDimensionsRC := models.AcquireRequestContext()
	defer ownDimensionsRC.Release()
	ownDimensionsRC.Metadata[tenant.MetadataKeyOrgID] = orgA
	ownDimensionsRC.Metadata["if_none_match"] = etag
	ownDimensionsRC.Metadata["edge_cache_worker_version"] = EdgeWorkerVersion
	ownDimensionsRC.Metadata["edge_region"] = "eu"
	ownDimensionsRC.Metadata["edge_worker_version"] = "7"
	ownDimensionsRC.Metadata["async_request"] = "true"
	ownDimensionsRC.Model = "gpt-4o"
	ownDimensionsRC.Request = makeReq("gpt-4o", "hello")
	p.ProcessRequest(context.Background(), ownDimensionsRC)
	if ownDimensionsRC.Metadata["cache_status"] != "hit_conditional" || ownDimensionsRC.Metadata["edge_cache_etag"] != etag {
		t.Fatalf("caller dimensions changed the conditional hit: %v", ownDimensionsRC.Metadata)
	}

	// Different org sending Org A's ETag must miss before priming Org B, and must
	// still not get hit_conditional even after Org B primes its own entry.
	otherOrgRC := models.AcquireRequestContext()
	defer otherOrgRC.Release()
	otherOrgRC.Metadata[tenant.MetadataKeyOrgID] = orgB
	otherOrgRC.Metadata["if_none_match"] = etag
	otherOrgRC.Model = "gpt-4o"
	otherOrgRC.Request = makeReq("gpt-4o", "hello")
	if res := p.ProcessRequest(context.Background(), otherOrgRC); res.Action != pipeline.Continue || otherOrgRC.Flags.CacheHit {
		t.Fatalf("other org got conditional hit before priming: action=%v status=%q", res.Action, otherOrgRC.Metadata["cache_status"])
	}
	otherOrgRC.Response = makeResp("resp-org-b")
	p.ProcessResponse(context.Background(), otherOrgRC)
	etagB := otherOrgRC.Metadata["edge_cache_etag"]
	if etagB == "" || etagB == etag {
		t.Fatalf("org B ETag = %q, want distinct non-empty ETag from org A (%q)", etagB, etag)
	}

	otherOrgWithOrgAETag := models.AcquireRequestContext()
	defer otherOrgWithOrgAETag.Release()
	otherOrgWithOrgAETag.Metadata[tenant.MetadataKeyOrgID] = orgB
	otherOrgWithOrgAETag.Metadata["if_none_match"] = etag
	otherOrgWithOrgAETag.Model = "gpt-4o"
	otherOrgWithOrgAETag.Request = makeReq("gpt-4o", "hello")
	p.ProcessRequest(context.Background(), otherOrgWithOrgAETag)
	if otherOrgWithOrgAETag.Metadata["cache_status"] == "hit_conditional" {
		t.Fatalf("org B unexpectedly got hit_conditional using org A ETag")
	}
	if otherOrgWithOrgAETag.Response == nil || otherOrgWithOrgAETag.Response.ID != "resp-org-b" {
		t.Fatalf("org B response = %v, want resp-org-b", otherOrgWithOrgAETag.Response)
	}

	otherOrgWithOwnETag := models.AcquireRequestContext()
	defer otherOrgWithOwnETag.Release()
	otherOrgWithOwnETag.Metadata[tenant.MetadataKeyOrgID] = orgB
	otherOrgWithOwnETag.Metadata["if_none_match"] = etagB
	otherOrgWithOwnETag.Model = "gpt-4o"
	otherOrgWithOwnETag.Request = makeReq("gpt-4o", "hello")
	p.ProcessRequest(context.Background(), otherOrgWithOwnETag)
	if otherOrgWithOwnETag.Metadata["cache_status"] != "hit_conditional" || otherOrgWithOwnETag.Response == nil || otherOrgWithOwnETag.Response.ID != "resp-org-b" {
		t.Fatalf("org B own ETag conditional hit failed: status=%q resp=%v", otherOrgWithOwnETag.Metadata["cache_status"], otherOrgWithOwnETag.Response)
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

	// Prime the ineligible model in the gateway store first so this test genuinely
	// Verifies that IsEligible(rc) gates CheckConditional before a 304 response.
	primeMiniRC := models.AcquireRequestContext()
	defer primeMiniRC.Release()
	primeMiniRC.Metadata[tenant.MetadataKeyOrgID] = orgA
	primeMiniRC.Model = "gpt-4o-mini"
	primeMiniRC.Request = makeReq("gpt-4o-mini", "hello")
	p.ProcessRequest(context.Background(), primeMiniRC)
	primeMiniRC.Response = makeResp("resp-mini")
	p.ProcessResponse(context.Background(), primeMiniRC)
	if primeMiniRC.Metadata["edge_cache"] != "SKIP" || primeMiniRC.Metadata["edge_cache_control"] != "no-store" || primeMiniRC.Metadata["edge_cache_etag"] != "" {
		t.Fatalf("ineligible model store headers = %v, want SKIP/no-store without ETag", primeMiniRC.Metadata)
	}

	ineligibleKey := BuildCacheKey(orgScope(primeMiniRC), "default", primeMiniRC.Request)
	ineligibleRC := models.AcquireRequestContext()
	defer ineligibleRC.Release()
	ineligibleRC.Metadata[tenant.MetadataKeyOrgID] = orgA
	ineligibleRC.Model = "gpt-4o-mini"
	ineligibleRC.Request = makeReq("gpt-4o-mini", "hello")
	storedMini, ok := p.store.Get(ineligibleKey)
	if !ok {
		t.Fatal("ineligible model response was not stored")
	}
	ineligibleRC.Metadata["if_none_match"] = edgeETag(ineligibleKey, storedMini)
	p.ProcessRequest(context.Background(), ineligibleRC)
	if ineligibleRC.Metadata["cache_status"] == "hit_conditional" {
		t.Fatalf("ineligible model got hit_conditional despite CacheableModels allowlist")
	}
	if ineligibleRC.Metadata["cache_status"] != "hit_exact" || ineligibleRC.Metadata["edge_cache"] != "SKIP" || ineligibleRC.Metadata["edge_cache_control"] != "no-store" {
		t.Fatalf("ineligible model metadata = %v, want hit_exact with edge SKIP/no-store", ineligibleRC.Metadata)
	}

	// Pre-v2 edge workers (edge_cache_region without current version, or old version marker)
	// must not receive hit_conditional or public edge cache headers.
	for _, tc := range []struct {
		name    string
		region  string
		version string
	}{
		{"legacy_worker_no_version", "us-east", ""},
		{"legacy_worker_v1", "us-east", "1"},
		{"unknown_version", "", "1"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata[tenant.MetadataKeyOrgID] = orgA
			rc.Metadata["if_none_match"] = etag
			if tc.region != "" {
				rc.Metadata["edge_cache_region"] = tc.region
			}
			if tc.version != "" {
				rc.Metadata["edge_cache_worker_version"] = tc.version
			}
			rc.Model = "gpt-4o"
			rc.Request = makeReq("gpt-4o", "hello")
			p.ProcessRequest(context.Background(), rc)
			if rc.Metadata["cache_status"] == "hit_conditional" {
				t.Fatalf("%s unexpectedly got hit_conditional", tc.name)
			}
			if rc.Metadata["edge_cache_control"] != "no-store" || rc.Metadata["edge_cache_etag"] != "" {
				t.Fatalf("%s edge headers = %v, want no-store without ETag", tc.name, rc.Metadata)
			}
		})
	}

	// Async requests must stay out of conditional 304 and still load full cached responses.
	asyncRC := models.AcquireRequestContext()
	defer asyncRC.Release()
	asyncRC.Metadata[tenant.MetadataKeyOrgID] = orgA
	asyncRC.Metadata["if_none_match"] = etag
	asyncRC.Metadata["edge_cache_async"] = "true"
	asyncRC.Model = "gpt-4o"
	asyncRC.Request = makeReq("gpt-4o", "hello")
	res = p.ProcessRequest(context.Background(), asyncRC)
	if res.Action != pipeline.ShortCircuit || asyncRC.Metadata["cache_status"] != "hit_exact" || asyncRC.Response == nil || asyncRC.Response.ID != "resp-1" {
		t.Fatalf("async conditional bypass failed: action=%v status=%q resp=%v", res.Action, asyncRC.Metadata["cache_status"], asyncRC.Response)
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
	unprimedRC.Metadata["if_none_match"] = edgeETag(unprimedKey, makeResp("never-stored"))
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

func TestEdgeProcessResponseClearsEdgeHeadersOnErrorAfterHit(t *testing.T) {
	p, _ := newTestPlugin()
	p.SetEdgeHandler(NewEdgeCacheHandler(config.CacheEdgeConfig{
		Enabled:    true,
		DefaultTTL: 120,
	}))

	primeRC := models.AcquireRequestContext()
	defer primeRC.Release()
	primeRC.Metadata[tenant.MetadataKeyOrgID] = orgA
	primeRC.Model = "gpt-4o"
	primeRC.Request = makeReq("gpt-4o", "guardrail-check")
	p.ProcessRequest(context.Background(), primeRC)
	primeRC.Response = makeResp("resp-1")
	p.ProcessResponse(context.Background(), primeRC)
	etag := primeRC.Metadata["edge_cache_etag"]

	for _, tc := range []struct {
		name        string
		ifNoneMatch string
	}{
		{"hit_exact", ""},
		{"hit_conditional", etag},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata[tenant.MetadataKeyOrgID] = orgA
			if tc.ifNoneMatch != "" {
				rc.Metadata["if_none_match"] = tc.ifNoneMatch
			}
			rc.Model = "gpt-4o"
			rc.Request = makeReq("gpt-4o", "guardrail-check")
			res := p.ProcessRequest(context.Background(), rc)
			if res.Action != pipeline.ShortCircuit || rc.Metadata["edge_cache_etag"] == "" {
				t.Fatalf("expected cache hit with edge metadata, got action=%v meta=%v", res.Action, rc.Metadata)
			}

			// Simulate a post-plugin error (e.g. output guardrail block) before cache ProcessResponse runs.
			rc.AddError(errors.New("blocked by output guardrail"))
			p.ProcessResponse(context.Background(), rc)

			for _, key := range []string{"edge_cache", "edge_cache_control", "edge_cache_vary", "edge_cache_etag"} {
				if v, ok := rc.Metadata[key]; ok {
					t.Errorf("%s retained %s=%q after post-hit error", tc.name, key, v)
				}
			}
		})
	}
}

// A refill under the same key (force-refresh, no-cache, expiry) must change the
// ETag, so a worker holding the older body cannot revalidate it with a 304.
func TestEdgeETagChangesWhenEntryIsRefilled(t *testing.T) {
	p := NewFromStore(cache.NewStore(8), 5*time.Minute)
	p.SetEdgeHandler(NewEdgeCacheHandler(config.CacheEdgeConfig{Enabled: true, DefaultTTL: 120}))

	store := func(id string, refresh bool) string {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.Metadata[tenant.MetadataKeyOrgID] = orgA
		rc.Model = "gpt-4o"
		rc.Request = makeReq("gpt-4o", "hello refill")
		if refresh {
			rc.Metadata["cache_force_refresh"] = "true"
		}
		p.ProcessRequest(context.Background(), rc)
		rc.Response = makeResp(id)
		p.ProcessResponse(context.Background(), rc)
		etag := rc.Metadata["edge_cache_etag"]
		if etag == "" {
			t.Fatalf("store %s: expected edge_cache_etag", id)
		}
		return etag
	}
	conditional := func(ifNoneMatch string) *models.RequestContext {
		rc := models.AcquireRequestContext()
		rc.Metadata[tenant.MetadataKeyOrgID] = orgA
		rc.Model = "gpt-4o"
		rc.Request = makeReq("gpt-4o", "hello refill")
		rc.Metadata["if_none_match"] = ifNoneMatch
		p.ProcessRequest(context.Background(), rc)
		return rc
	}

	oldETag := store("resp-old", false)
	newETag := store("resp-new", true)
	if oldETag == newETag {
		t.Fatalf("ETag %s did not change after the entry was refilled", oldETag)
	}

	stale := conditional(oldETag)
	defer stale.Release()
	if stale.Metadata["cache_status"] != "hit_exact" || stale.Response == nil || stale.Response.ID != "resp-new" {
		t.Fatalf("stale ETag: status=%q resp=%v, want hit_exact with the refilled body", stale.Metadata["cache_status"], stale.Response)
	}
	if stale.Metadata["edge_cache_etag"] != newETag {
		t.Fatalf("stale ETag: served ETag %q, want %q", stale.Metadata["edge_cache_etag"], newETag)
	}

	fresh := conditional(newETag)
	defer fresh.Release()
	if fresh.Metadata["cache_status"] != "hit_conditional" || fresh.Response == nil || fresh.Response.ID != "resp-new" {
		t.Fatalf("current ETag: status=%q resp=%v, want hit_conditional", fresh.Metadata["cache_status"], fresh.Response)
	}
}

// A semantic hit serves an entry stored under another request's key; it must
// not carry an ETag that would revalidate against this request's exact key.
func TestEdgeSemanticHitHasNoETag(t *testing.T) {
	p, _, _ := newTestSemanticPlugin()
	p.SetEdgeHandler(NewEdgeCacheHandler(config.CacheEdgeConfig{Enabled: true, DefaultTTL: 120}))

	rc1 := models.AcquireRequestContext()
	rc1.Request = makeReq("gpt-4o", "what is the capital of France")
	rc1.Model = "gpt-4o"
	p.ProcessRequest(context.Background(), rc1)
	rc1.Response = makeResp("france-resp")
	p.ProcessResponse(context.Background(), rc1)
	if rc1.Metadata["edge_cache_etag"] == "" {
		t.Fatal("exact store should carry an ETag")
	}
	rc1.Release()

	rc2 := models.AcquireRequestContext()
	defer rc2.Release()
	rc2.Request = makeReq("gpt-4o", "what is the capital of france?")
	rc2.Model = "gpt-4o"
	p.ProcessRequest(context.Background(), rc2)
	if rc2.Metadata["cache_status"] != "hit_semantic" {
		t.Fatalf("cache_status = %q, want hit_semantic", rc2.Metadata["cache_status"])
	}
	if etag := rc2.Metadata["edge_cache_etag"]; etag != "" {
		t.Fatalf("semantic hit carries ETag %q", etag)
	}
}
