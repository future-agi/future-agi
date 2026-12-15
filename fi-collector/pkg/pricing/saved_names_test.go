package pricing

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"
	"time"

	"go.opentelemetry.io/collector/pdata/ptrace"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/pricingname"
)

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
	group := ptrace.NewTraces().ResourceSpans().AppendEmpty()
	group.ScopeSpans().AppendEmpty().Spans().AppendEmpty().Attributes().PutStr("gen_ai.request.model", name)
	saved := pricingname.NewSavedNames()
	saved.Save([]string{"redacting"}, []ptrace.ResourceSpans{group})
	ctx := pricingname.WithSavedNames(auth.WithResolvedContext(context.Background(), &auth.ResolveResult{WorkspaceID: "ws"}, ""), saved)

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
