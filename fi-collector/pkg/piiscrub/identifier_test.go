package piiscrub

import (
	"testing"

	"go.opentelemetry.io/collector/pdata/ptrace"
)

// Dated model ids carry an eight-digit date (or a dashed date) that the
// phone shape matcher would mask. The backend keeps them, so distinct models
// must not collapse into one stored value.
var identifierDatedModelIDs = []string{
	"claude-3-5-sonnet-20241022",
	"claude-sonnet-4-20250514",
	"o1-2024-12-17",
	"claude-haiku-4-5-20251001",
	"gpt-4o-2024-08-06",
}

func identifierScrubSpan(t *testing.T, c *Cache, put func(sp ptrace.Span)) ptrace.Span {
	t.Helper()
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	put(sp)
	if _, err := ScrubResourceSpansWithStats(rs, c); err != nil {
		t.Fatalf("ScrubResourceSpansWithStats: %v", err)
	}
	return sp
}

func identifierGet(t *testing.T, sp ptrace.Span, key string) string {
	t.Helper()
	v, ok := sp.Attributes().Get(key)
	if !ok {
		t.Fatalf("attribute %s missing", key)
	}
	return v.Str()
}

func TestDatedModelIDsKeptUnderModelAndProviderKeys(t *testing.T) {
	keys := []string{
		"llm.model_name", "gen_ai.request.model", "gen_ai.response.model",
		"llm.request.model", "langfuse.observation.model.name", "LLM.Model_Name",
		"gen_ai.provider.name", "llm.system", "gen_ai.system", "llm.vendor", "llm.provider",
	}
	for _, id := range identifierDatedModelIDs {
		for _, key := range keys {
			sp := identifierScrubSpan(t, NewCache(), func(sp ptrace.Span) { sp.Attributes().PutStr(key, id) })
			if got := identifierGet(t, sp, key); got != id {
				t.Errorf("%s = %q, want %q unchanged", key, got, id)
			}
		}
	}
}

func TestIdentifierKeysStillScrubOtherEntitiesAndBarePhones(t *testing.T) {
	sp := identifierScrubSpan(t, NewCache(), func(sp ptrace.Span) {
		a := sp.Attributes()
		a.PutStr("llm.model_name", "user@example.com")
		a.PutStr("gen_ai.request.model", "gpt-4o for user@example.com")
		a.PutStr("llm.request.model", "ring 212-555-0123")
		a.PutStr("gen_ai.system", "212-555-0123")
		a.PutStr("metadata", `{"tier": "gold", "phone": "call 212-555-0123"}`)
		a.PutStr("input.value", "my number is 2025550142")
	})
	for key, want := range map[string]string{
		"llm.model_name":       "<EMAIL_ADDRESS>",
		"gen_ai.request.model": "gpt-4o for <EMAIL_ADDRESS>",
		"llm.request.model":    "ring <PHONE_NUMBER>",
		"gen_ai.system":        "<PHONE_NUMBER>",
		"input.value":          "my number is <PHONE_NUMBER>",
	} {
		if got := identifierGet(t, sp, key); got != want {
			t.Errorf("%s = %q, want %q", key, got, want)
		}
	}
	// Free-text metadata keeps the full phone matcher.
	if got := identifierGet(t, sp, "metadata"); got != `{"tier": "gold", "phone": "call <PHONE_NUMBER>"}` {
		t.Errorf("metadata = %q, want its phone number masked", got)
	}
}

// One Cache serves the whole project. A text scanned under a content key
// must not answer the same text under a model key, or the reverse.
func TestIdentifierScanIsCachedApartFromContentScan(t *testing.T) {
	const id = "claude-3-5-sonnet-20241022"
	const masked = "claude-3-5-sonnet-<PHONE_NUMBER>"
	for _, order := range [][]string{{"input.value", "llm.model_name"}, {"llm.model_name", "input.value"}} {
		c := NewCache()
		sp := identifierScrubSpan(t, c, func(sp ptrace.Span) {
			for _, k := range order {
				sp.Attributes().PutStr(k, id)
			}
		})
		if got := identifierGet(t, sp, "llm.model_name"); got != id {
			t.Errorf("order %v: llm.model_name = %q, want %q", order, got, id)
		}
		if got := identifierGet(t, sp, "input.value"); got != masked {
			t.Errorf("order %v: input.value = %q, want %q", order, got, masked)
		}
	}
}

func TestValueIsIdentifierToken(t *testing.T) {
	for text, want := range map[string]bool{
		"o1-2024-12-17":     true,
		"gpt-4o-2024-08-06": true,
		"212-555-0123":      false,
		"ring 212-555-0123": false,
		"2025550142":        false,
		"":                  false,
	} {
		if got := valueIsIdentifierToken(text); got != want {
			t.Errorf("valueIsIdentifierToken(%q) = %v, want %v", text, got, want)
		}
	}
}

func TestEventIdentifierKeyMatchesDemand(t *testing.T) {
	rs := ptrace.NewResourceSpans()
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	ev := sp.Events().AppendEmpty()
	ev.SetName("evt")
	ev.Attributes().PutStr("llm.model_name", "212-555-0123")

	demand := new(ProjectDemand).Add(rs)
	cache := NewCache()
	_, err := ScrubResourceSpans(rs, cache)
	if err != nil {
		t.Fatalf("ScrubResourceSpans: %v", err)
	}
	if demand <= 0 {
		t.Fatalf("demand = %d, want > 0: the walk scans every span event attribute, so the estimate must count it", demand)
	}
	if got, _ := ev.Attributes().Get("llm.model_name"); got.Str() != "<PHONE_NUMBER>" {
		t.Fatalf("event attr llm.model_name = %q, want <PHONE_NUMBER> (scoped to span/resource attributes)", got.Str())
	}
}
