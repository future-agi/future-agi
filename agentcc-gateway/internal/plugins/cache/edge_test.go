package cache

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// edgeTestEntry is the stored response the ETags in these tests derive from.
var edgeTestEntry = &models.ChatCompletionResponse{ID: "resp-edge-test", Model: "gpt-4o"}

func TestEdgeCacheHandlerRejectsCallerSuppliedOptIn(t *testing.T) {
	h := NewEdgeCacheHandler(config.CacheEdgeConfig{
		Enabled:      true,
		RequireOptIn: true,
		DefaultTTL:   120,
	})

	for _, keyVariant := range []string{"edge_cache_opt_in", "EDGE_CACHE_OPT_IN", "Edge_Cache_Opt_In"} {
		t.Run(keyVariant, func(t *testing.T) {
			rc := &models.RequestContext{
				Model: "gpt-4o",
				Metadata: map[string]string{
					"edge_cache_opt_in": "true",
					"cache_key":         "key-123",
				},
				CustomMetadataKeys: []string{keyVariant},
			}
			if h.IsEligible(rc) {
				t.Fatalf("IsEligible() = true with caller-supplied %q, want false", keyVariant)
			}
			h.SetHeaders(rc, "HIT", edgeTestEntry)
			if rc.Metadata["edge_cache"] != "SKIP" || rc.Metadata["edge_cache_control"] != "no-store" {
				t.Fatalf("SetHeaders() = (%q, %q), want (SKIP, no-store)", rc.Metadata["edge_cache"], rc.Metadata["edge_cache_control"])
			}
			if h.CheckConditional(rc, edgeETag("key-123", edgeTestEntry), edgeTestEntry) {
				t.Fatalf("CheckConditional() = true with caller-supplied %q, want false", keyVariant)
			}
		})
	}
}

func TestEdgeCacheHandlerAcceptsServerOptIn(t *testing.T) {
	h := NewEdgeCacheHandler(config.CacheEdgeConfig{
		Enabled:      true,
		RequireOptIn: true,
		DefaultTTL:   120,
	})

	rc := &models.RequestContext{
		Model: "gpt-4o",
		Metadata: map[string]string{
			"edge_cache_opt_in": "true",
			"cache_key":         "key-123",
		},
	}
	if !h.IsEligible(rc) {
		t.Fatal("IsEligible() = false for server-set opt-in, want true")
	}
	h.SetHeaders(rc, "MISS", edgeTestEntry)
	if rc.Metadata["edge_cache"] != "MISS" || rc.Metadata["edge_cache_control"] != "public, max-age=120" {
		t.Fatalf("SetHeaders() = (%q, %q), want (MISS, public, max-age=120)", rc.Metadata["edge_cache"], rc.Metadata["edge_cache_control"])
	}
	if !h.CheckConditional(rc, edgeETag("key-123", edgeTestEntry), edgeTestEntry) {
		t.Fatal("CheckConditional() = false for eligible matching ETag, want true")
	}
}

func TestEdgeCacheHandlerCheckConditionalRequiresEligibility(t *testing.T) {
	cases := []struct {
		name string
		cfg  config.CacheEdgeConfig
		rc   *models.RequestContext
	}{
		{
			name: "missing_opt_in",
			cfg:  config.CacheEdgeConfig{Enabled: true, RequireOptIn: true},
			rc: &models.RequestContext{
				Model:    "gpt-4o",
				Metadata: map[string]string{"cache_key": "key-abc"},
			},
		},
		{
			name: "streaming_request",
			cfg:  config.CacheEdgeConfig{Enabled: true},
			rc: &models.RequestContext{
				Model:    "gpt-4o",
				IsStream: true,
				Metadata: map[string]string{"cache_key": "key-abc"},
			},
		},
		{
			name: "non_cacheable_model",
			cfg:  config.CacheEdgeConfig{Enabled: true, CacheableModels: []string{"gpt-4o-mini"}},
			rc: &models.RequestContext{
				Model:    "gpt-4o",
				Metadata: map[string]string{"cache_key": "key-abc"},
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			h := NewEdgeCacheHandler(tc.cfg)
			if h.CheckConditional(tc.rc, edgeETag("key-abc", edgeTestEntry), edgeTestEntry) {
				t.Fatalf("CheckConditional() = true for ineligible case %s, want false", tc.name)
			}
		})
	}
}
