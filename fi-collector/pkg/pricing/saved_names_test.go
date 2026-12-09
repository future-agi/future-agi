package pricing

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"
	"time"

	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
)

// savedNamesGroup is one resource group holding one span per model name,
// with span IDs 1, 2, ... in one trace.
func savedNamesGroup(models ...string) ptrace.ResourceSpans {
	rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
	spans := rs.ScopeSpans().AppendEmpty().Spans()
	for i, model := range models {
		sp := spans.AppendEmpty()
		sp.SetTraceID(pcommon.TraceID{0xaa, 1})
		sp.SetSpanID(pcommon.SpanID{0xbb, byte(i + 1)})
		sp.Attributes().PutStr("gen_ai.request.model", model)
	}
	return rs
}

func savedModel(t *testing.T, s *SavedNames, project string, span byte) (string, bool) {
	t.Helper()
	name, ok := s.Lookup(project, pcommon.TraceID{0xaa, 1}, pcommon.SpanID{0xbb, span})
	return name.Model(), ok
}

func TestSavedNamesLookup(t *testing.T) {
	s := NewSavedNames()
	s.Save([]string{"p"}, []ptrace.ResourceSpans{savedNamesGroup("gpt-4o", "")})
	if model, ok := savedModel(t, s, "p", 1); !ok || model != "gpt-4o" {
		t.Fatalf("saved model = %q, %v", model, ok)
	}
	// A span that had no model name before the scrub keeps none.
	if model, ok := savedModel(t, s, "p", 2); !ok || model != "" {
		t.Fatalf("empty saved model = %q, %v", model, ok)
	}
	// The same IDs in another project, or an unsaved span, have no record.
	if _, ok := savedModel(t, s, "other", 1); ok {
		t.Fatal("another project's span used a saved name")
	}
	if _, ok := savedModel(t, s, "p", 3); ok {
		t.Fatal("an unsaved span has a record")
	}
	if !s.Redacts("p") || s.Redacts("other") {
		t.Fatal("Redacts does not match the saved projects")
	}
}

// A later attempt, even one that reads an already scrubbed value, never
// replaces a saved name; it only adds spans not yet recorded.
func TestSavedNamesRetryKeepsFirstRecord(t *testing.T) {
	s := NewSavedNames()
	s.Save([]string{"p"}, []ptrace.ResourceSpans{savedNamesGroup("ft:acme:jane.doe@example.com")})
	s.Save([]string{"p", "q"}, []ptrace.ResourceSpans{
		savedNamesGroup("ft:acme:<EMAIL_ADDRESS>", "gpt-4o"),
		savedNamesGroup("claude-3-5-sonnet-20241022"),
	})
	if model, ok := savedModel(t, s, "p", 1); !ok || model != "ft:acme:jane.doe@example.com" {
		t.Fatalf("retry replaced the saved name: %q, %v", model, ok)
	}
	if model, ok := savedModel(t, s, "p", 2); !ok || model != "gpt-4o" {
		t.Fatalf("retry did not add a new span: %q, %v", model, ok)
	}
	if model, ok := savedModel(t, s, "q", 1); !ok || model != "claude-3-5-sonnet-20241022" || !s.Redacts("q") {
		t.Fatalf("retry did not add a new project: %q, %v", model, ok)
	}
}

// Spans of one project that share their IDs within an attempt, with
// different values, are priced from neither value.
func TestSavedNamesDuplicateIDsWithinAnAttempt(t *testing.T) {
	differ := savedNamesGroup("gpt-4o", "gpt-4o-mini")
	differ.ScopeSpans().At(0).Spans().At(1).SetSpanID(pcommon.SpanID{0xbb, 1})
	same := savedNamesGroup("gpt-4o")
	s := NewSavedNames()
	s.Save([]string{"p", "q", "q"}, []ptrace.ResourceSpans{differ, same, same})
	if _, ok := savedModel(t, s, "p", 1); ok {
		t.Fatal("conflicting spans kept a saved name")
	}
	if model, ok := savedModel(t, s, "q", 1); !ok || model != "gpt-4o" {
		t.Fatalf("identical repeats lost the saved name: %q, %v", model, ok)
	}
	// A later attempt does not revive a void record.
	s.Save([]string{"p"}, []ptrace.ResourceSpans{savedNamesGroup("gpt-4o")})
	if _, ok := savedModel(t, s, "p", 1); ok {
		t.Fatal("a later attempt replaced a void record")
	}
}

func TestSavedNamesNilAndContext(t *testing.T) {
	var s *SavedNames
	s.Save([]string{"p"}, []ptrace.ResourceSpans{savedNamesGroup("gpt-4o")})
	if _, ok := s.Lookup("p", pcommon.TraceID{}, pcommon.SpanID{}); ok || s.Redacts("p") {
		t.Fatal("a nil record answered a lookup")
	}
	if SavedNamesFrom(context.Background()) != nil {
		t.Fatal("a context without a record returned one")
	}
	saved := NewSavedNames()
	if SavedNamesFrom(WithSavedNames(context.Background(), saved)) != saved {
		t.Fatal("the attached record was not returned")
	}
}

// A failed custom price lookup for a project whose values are scrubbed logs
// neither the name it was sent with nor an error text repeating it, and the
// cache is not keyed by the name.
func TestCustomPricingMissLogsNoSavedName(t *testing.T) {
	const name = "ft:acme:jane.doe@example.com"
	var logs bytes.Buffer
	db := &fakeDB{row: fakeRow{err: errors.New("lookup of " + name + " failed")}}
	custom := NewCustomPricing(db, time.Hour, slog.New(slog.NewTextHandler(&logs, nil)))
	tbl, err := LoadTable("testdata/prices_fixture.json")
	if err != nil {
		t.Fatal(err)
	}
	p := New(tbl, custom)
	saved := NewSavedNames()
	saved.Save([]string{"redacting"}, []ptrace.ResourceSpans{savedNamesGroup(name)})
	ctx := WithSavedNames(auth.WithResolvedContext(context.Background(), &auth.ResolveResult{WorkspaceID: "ws"}, ""), saved)

	if _, ok := p.TokenCost(ctx, "org-a", name, 10, 10, "redacting"); ok {
		t.Fatal("a failed lookup priced the span")
	}
	if _, ok := p.OpenRouterTokenCost(ctx, "org-b", name, 10, 10, "redacting"); ok {
		t.Fatal("a failed lookup priced the span")
	}
	if db.calls != 2 {
		t.Fatalf("lookups = %d, want 2", db.calls)
	}
	out := logs.String()
	if strings.Contains(out, name) || strings.Contains(out, "jane.doe") || strings.Count(out, "model_digest=") != 2 {
		t.Fatal("a pricing miss log named the saved model, or logged no digest")
	}
	custom.mu.RLock()
	for key := range custom.cache {
		if strings.Contains(key, name) || strings.Contains(key, "jane.doe") {
			t.Error("the price cache is keyed by the model name")
		}
	}
	custom.mu.RUnlock()

	// A project whose values are not scrubbed keeps the name in the log.
	logs.Reset()
	p.TokenCost(ctx, "org-c", name, 10, 10, "not-redacting")
	if !strings.Contains(logs.String(), name) {
		t.Fatal("the miss log for a project without redaction lost the model name")
	}
}
