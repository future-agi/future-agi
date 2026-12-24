package cache

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/cache"
)

func TestBuildCacheKey_ReasoningEffort(t *testing.T) {
	t.Run("empty_extra_matches_nil_extra", func(t *testing.T) {
		req := makeReq("gemini-3.8-flash", "hello")
		want := BuildCacheKey(cache.NoOrgScope, "default", req)
		if want == "" {
			t.Fatal("BuildCacheKey returned empty key for valid request")
		}

		emptyExtra := makeReq("gemini-3.8-flash", "hello")
		emptyExtra.Extra = map[string]json.RawMessage{}
		if got := BuildCacheKey(cache.NoOrgScope, "default", emptyExtra); got != want {
			t.Fatalf("BuildCacheKey with empty Extra = %q, want %q", got, want)
		}
	})

	t.Run("different_levels_split_exact_key_and_semantic_partition", func(t *testing.T) {
		noEffort := makeReq("gemini-3.8-flash", "hello")
		lowReq := makeReq("gemini-3.8-flash", "hello")
		lowReq.Extra = map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"low"`)}
		highReq := makeReq("gemini-3.8-flash", "hello")
		highReq.Extra = map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"high"`)}

		kNone := BuildCacheKey(cache.NoOrgScope, "default", noEffort)
		kLow := BuildCacheKey(cache.NoOrgScope, "default", lowReq)
		kHigh := BuildCacheKey(cache.NoOrgScope, "default", highReq)
		if kNone == kLow || kLow == kHigh || kNone == kHigh {
			t.Fatalf("expected distinct keys across levels: none=%q low=%q high=%q", kNone, kLow, kHigh)
		}

		pNone := semanticPartition(cache.NoOrgScope, "default", noEffort)
		pLow := semanticPartition(cache.NoOrgScope, "default", lowReq)
		pHigh := semanticPartition(cache.NoOrgScope, "default", highReq)
		if pNone == pLow || pLow == pHigh || pNone == pHigh {
			t.Fatalf("expected distinct semantic partitions across levels: none=%q low=%q high=%q", pNone, pLow, pHigh)
		}

		lowCopy := makeReq("gemini-3.8-flash", "hello")
		lowCopy.TranslatedFrom = "anthropic"
		lowCopy.Extra = map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"low"`)}
		if got := BuildCacheKey(cache.NoOrgScope, "default", lowCopy); got != kLow {
			t.Fatalf("same level across routes should share key: got %q, want %q", got, kLow)
		}
	})
}
