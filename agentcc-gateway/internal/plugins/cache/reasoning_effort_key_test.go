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

		// Translated Messages calls to Gemini 3 suppress thought summaries upstream,
		// so they must not share exact or semantic cache entries with chat calls.
		lowMessages := makeReq("gemini-3.8-flash", "hello")
		lowMessages.TranslatedFrom = "anthropic"
		lowMessages.Extra = map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"low"`)}
		if got := BuildCacheKey(cache.NoOrgScope, "default", lowMessages); got == kLow {
			t.Fatalf("Gemini 3 Messages low-effort key collided with chat key: %q", got)
		}
		if got := semanticPartition(cache.NoOrgScope, "default", lowMessages); got == pLow {
			t.Fatalf("Gemini 3 Messages low-effort semantic partition collided with chat partition: %q", got)
		}

		// Gemini 4 requests thought summaries on both routes and keeps a shared key.
		g4Chat := makeReq("gemini-4-hydrogen", "hello")
		g4Chat.Extra = map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"low"`)}
		g4Messages := makeReq("gemini-4-hydrogen", "hello")
		g4Messages.TranslatedFrom = "anthropic"
		g4Messages.Extra = map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"low"`)}
		if got, want := BuildCacheKey(cache.NoOrgScope, "default", g4Messages), BuildCacheKey(cache.NoOrgScope, "default", g4Chat); got != want {
			t.Fatalf("Gemini 4 same level across routes should share key: got %q, want %q", got, want)
		}
	})
}
