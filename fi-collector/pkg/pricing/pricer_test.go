package pricing

import (
	"context"
	"log/slog"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"go.opentelemetry.io/collector/pdata/ptrace"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
)

func observePricingContext() context.Context {
	resolved := &auth.ResolveResult{WorkspaceID: "workspace"}
	resolved.SetProjectTypesInWorkspace("workspace", map[string]string{"project": auth.ProjectTypeObserve, "experiment": "experiment"})
	return WithProjectTypes(auth.WithResolvedContext(context.Background(), resolved, ""), pricingTraces("project", "experiment"))
}

func pricingTraces(ids ...string) ptrace.Traces {
	td := ptrace.NewTraces()
	for _, id := range ids {
		r := td.ResourceSpans().AppendEmpty()
		r.Resource().Attributes().PutStr("fi.project_id", id)
		r.Resource().Attributes().PutStr("project_type", "observe")
		r.ScopeSpans().AppendEmpty().Spans().AppendEmpty().SetName("test")
	}
	return td
}

func TestTokenCostUsesRequestSnapshot(t *testing.T) {
	resolved := &auth.ResolveResult{WorkspaceID: "ws"}
	resolved.SetProjectTypesInWorkspace("ws", map[string]string{"p": auth.ProjectTypeObserve})
	ctx := auth.WithResolvedContext(context.Background(), resolved, "")
	td := pricingTraces("p", "p", "unknown")
	marshaler := &ptrace.ProtoMarshaler{}
	before, err := marshaler.MarshalTraces(td)
	if err != nil {
		t.Fatal(err)
	}
	batch := WithProjectTypes(ctx, td)
	p := newTestPricer(t, &fakeDB{row: fakeRow{in: 2.5}})
	price := func(c context.Context, id string, want float64) {
		t.Helper()
		got, ok := p.TokenCost(c, "org", "custom", 1_000_000, 0, id)
		if !ok || got != want {
			t.Fatalf("%s: got %v, found %v; want %v", id, got, ok, want)
		}
	}
	price(batch, "p", 2.5)
	resolved.DeleteProjectByID("p")
	resolved.SetProjectTypesInWorkspace("ws", map[string]string{"unknown": auth.ProjectTypeObserve})
	price(batch, "p", 2.5)
	price(batch, "unknown", 2500)
	fresh := WithProjectTypes(ctx, td)
	price(fresh, "p", 2500)
	price(fresh, "unknown", 2.5)
	after, err := marshaler.MarshalTraces(td)
	if err != nil {
		t.Fatal(err)
	}
	if string(before) != string(after) {
		t.Fatal("pricing changed the accepted payload")
	}
}

func newTestPricer(t *testing.T, db rowQuerier) *Pricer {
	tbl, err := LoadTable("testdata/prices_fixture.json")
	if err != nil {
		t.Fatal(err)
	}
	var custom *CustomPricing
	if db != nil {
		custom = NewCustomPricing(db, time.Hour, slog.Default())
	}
	return New(tbl, custom)
}

func TestTokenCost_GateConditions(t *testing.T) {
	p := newTestPricer(t, nil)
	// Django: `if model and (prompt > 0 or completion > 0)` — else cost 0.
	if _, ok := p.TokenCost(observePricingContext(), "org", "", 100, 100, "project"); ok {
		t.Fatal("empty model must not price")
	}
	if _, ok := p.TokenCost(observePricingContext(), "org", "gpt-4o", 0, 0, "project"); ok {
		t.Fatal("zero tokens must not price")
	}
}

func TestTokenCost_ExactCustomPriceWins(t *testing.T) {
	if got, ok := newTestPricer(t, nil).TokenCost(observePricingContext(), "org", "gpt.4o", 1000, 0, "project"); ok {
		t.Fatalf("gpt.4o borrowed the gpt-4o rate: %v", got)
	}
	p := newTestPricer(t, &fakeDB{row: fakeRow{in: 100, out: 100}})
	for _, model := range []string{"gpt-4o", "gpt.4o", "acme-v1"} {
		c, ok := p.TokenCost(observePricingContext(), "org", model, 1000, 0, "project")
		if !ok || c != 0.10 {
			t.Fatalf("%s: custom price expected, got %v ok=%v", model, c, ok)
		}
	}
	if got, ok := p.TokenCost(observePricingContext(), "org", "acme-v1", 1000, 0, "experiment"); !ok || got != 100 {
		t.Fatalf("experiment custom price: got %v ok=%v, want 100", got, ok)
	}
	// A price that overrides a catalogue key is per million in experiments too.
	if got, ok := p.TokenCost(observePricingContext(), "org", "gpt-4o", 1000, 0, "experiment"); !ok || got != 0.10 {
		t.Fatalf("experiment catalogue override: got %v ok=%v, want 0.10", got, ok)
	}
}

func workspacePricingContext(ws string) context.Context {
	resolved := &auth.ResolveResult{WorkspaceID: ws}
	resolved.SetProjectTypesInWorkspace(ws, map[string]string{"project": auth.ProjectTypeObserve})
	return WithProjectTypes(auth.WithResolvedContext(context.Background(), resolved, ""), pricingTraces("project"))
}

// One workspace's price for a catalogue model never prices a sibling
// workspace's span, cold or warm, in either order. Without an authenticated
// workspace the catalogue prices it and no price is read.
func TestTokenCost_CustomRateScopedToWorkspace(t *testing.T) {
	want := map[string]float64{"ws-a": 0.10, "ws-b": 1000 * 2.5e-6}
	for _, order := range [][]string{{"ws-a", "ws-b"}, {"ws-b", "ws-a"}} {
		p := newTestPricer(t, &fakeDB{rows: map[[3]string]fakeRow{{"org", "gpt-4o", "ws-a"}: {in: 100}}})
		for _, pass := range []string{"cold", "warm"} {
			for _, ws := range order {
				got, ok := p.TokenCost(workspacePricingContext(ws), "org", "gpt-4o", 1000, 0, "project")
				if !ok || !nearCost(got, want[ws]) {
					t.Fatalf("%v %s %s: got %v ok=%v, want %v", order, pass, ws, got, ok, want[ws])
				}
			}
		}
	}
	db := &fakeDB{row: fakeRow{in: 100}}
	got, ok := newTestPricer(t, db).TokenCost(context.Background(), "org", "gpt-4o", 1000, 0, "project")
	if !ok || !nearCost(got, want["ws-b"]) || db.calls != 0 {
		t.Fatalf("no workspace: got %v ok=%v after %d queries, want the catalogue rate", got, ok, db.calls)
	}
}

func TestTokenCost_NoCustomConfigured(t *testing.T) {
	p := newTestPricer(t, nil) // custom == nil (e.g. no PG configured)
	if _, ok := p.TokenCost(observePricingContext(), "org", "acme-v1", 10, 10, "project"); ok {
		t.Fatal("unknown model without custom pricing must return ok=false")
	}
}

func TestTokenCost_CustomConfiguredButNoOrgID(t *testing.T) {
	// custom != nil but orgID == "" — table-miss model must return (0,false)
	// without ever querying the DB (Pricer's `orgID != ""` gate).
	db := &fakeDB{row: fakeRow{in: 100, out: 100}}
	p := newTestPricer(t, db)
	if _, ok := p.TokenCost(observePricingContext(), "", "acme-v1", 10, 10, "project"); ok {
		t.Fatal("want ok=false when orgID is empty, even with custom pricing configured")
	}
	if db.calls != 0 {
		t.Fatalf("DB must not be queried when orgID is empty, got %d calls", db.calls)
	}
}

func TestTokenCost_CustomNotFound(t *testing.T) {
	db := &fakeDB{row: fakeRow{err: pgx.ErrNoRows}}
	p := newTestPricer(t, db)
	if _, ok := p.TokenCost(observePricingContext(), "org", "ghost", 10, 10, "project"); ok {
		t.Fatal("want ok=false when neither table nor custom knows the model")
	}
}

// The prefix fallback runs only after the exact table and the org's custom
// price both miss, and an org's custom price for the exact name wins.
func TestTokenCost_ProviderPrefixedFallback(t *testing.T) {
	// No custom pricing: openai/gpt-4o prices as gpt-4o.
	p := newTestPricer(t, nil)
	c, ok := p.TokenCost(observePricingContext(), "org", "openai/gpt-4o", 1000, 500, "project")
	if !ok || c < 0.00749 || c > 0.00751 {
		t.Fatalf("fallback price expected: %v ok=%v", c, ok)
	}

	// Custom pricing knows the exact name: it wins over the fallback.
	db := &fakeDB{row: fakeRow{in: 100, out: 100}}
	p = newTestPricer(t, db)
	c, ok = p.TokenCost(observePricingContext(), "org", "openai/gpt-4o", 1000, 0, "project")
	if !ok || c != 0.10 {
		t.Fatalf("custom price expected: %v ok=%v", c, ok)
	}

	// Custom pricing misses: the fallback still prices, after one lookup.
	db = &fakeDB{row: fakeRow{err: pgx.ErrNoRows}}
	p = newTestPricer(t, db)
	c, ok = p.TokenCost(observePricingContext(), "org", "openai/gpt-4o", 1000, 500, "project")
	if !ok || c < 0.00749 || c > 0.00751 {
		t.Fatalf("fallback after custom miss expected: %v ok=%v", c, ok)
	}
	if db.calls != 1 {
		t.Fatalf("custom lookups = %d, want 1 (for the exact name only)", db.calls)
	}

	// A prefix that isn't the entry's provider stays unpriced.
	if c, ok := p.TokenCost(observePricingContext(), "org", "my-proxy/gpt-4o", 1000, 500, "project"); ok {
		t.Fatalf("my-proxy/gpt-4o must not price, got %v", c)
	}
}

func TestTokenCost_ClaudeVersionAliases(t *testing.T) {
	tbl, err := parseTable([]byte(`{
		"claude-sonnet-5-5": {"input_cost_per_token": 2e-6, "output_cost_per_token": 1e-5, "litellm_provider": "anthropic"},
		"us.anthropic.claude-sonnet-5-5": {"input_cost_per_token": 2.2e-6, "output_cost_per_token": 1.1e-5},
		"claude-haiku-5.5": {"input_cost_per_token": 3e-6},
		"claude-haiku-5-5": {"input_cost_per_token": 4e-6},
		"amazon-nova/nova-micro-v1": {"input_cost_per_token": 1e-6}
	}`), false)
	if err != nil {
		t.Fatal(err)
	}
	p := New(tbl, nil)
	ctx := observePricingContext()
	for _, tc := range []struct {
		model string
		want  float64
	}{
		{"claude-sonnet-5.5", 0.007},
		{"claude-haiku-5.5", 0.003},
		{"anthropic/claude-sonnet-5-5", 0.007},
		{"anthropic/claude-sonnet-5.5", 0.007},
		{"us.anthropic.claude-sonnet-5-5", 0.0077},
		{"us.anthropic.claude-sonnet-5.5", 0.0077},
	} {
		if got, ok := p.TokenCost(ctx, "org", tc.model, 1000, 500, "project"); !ok || !nearCost(got, tc.want) {
			t.Errorf("%s: got %v ok=%v, want %v", tc.model, got, ok, tc.want)
		}
	}
	if got, ok := p.TokenCost(ctx, "org", "other/claude-sonnet-5.5", 1000, 500, "project"); ok {
		t.Errorf("other provider borrowed Anthropic rate: %v", got)
	}
	// The org prices exactly these IDs; any other ID finds no row.
	p = New(tbl, NewCustomPricing(&fakeDB{rows: map[[3]string]fakeRow{
		{"org", "claude-sonnet-5.5", "workspace"}:         {in: 100},
		{"org", "amazon.nova/nova-micro-v1", "workspace"}: {in: 100},
	}}, time.Hour, slog.Default()))
	for _, model := range []string{"claude-sonnet-5.5", "amazon.nova/nova-micro-v1"} {
		if got, ok := p.TokenCost(ctx, "org", model, 1000, 500, "project"); !ok || !nearCost(got, 0.10) {
			t.Errorf("%s: got %v ok=%v, want exact custom price 0.10", model, got, ok)
		}
	}
	if got, ok := p.TokenCost(ctx, "org", "claude-sonnet-5-5", 1000, 500, "project"); !ok || !nearCost(got, 0.007) {
		t.Errorf("dashed ID took the dotted ID's custom price: got %v ok=%v, want catalogue 0.007", got, ok)
	}
}

// Every catalogued Claude family prices its dotted version from the bundled
// dashed key; a non-Claude name never borrows a dashed key.
func TestTokenCost_BundledClaudeFamilies(t *testing.T) {
	tbl, err := LoadTable("")
	if err != nil {
		t.Fatal(err)
	}
	p := New(tbl, nil)
	for _, model := range []string{"claude-fable-5.1", "claude-fable-5-1", "claude-mythos-5.1", "claude-mythos-5-1"} {
		if got, ok := p.TokenCost(context.Background(), "org", model, 1000, 0, "project"); !ok || !nearCost(got, 1000*1e-5) {
			t.Errorf("%s: got %v ok=%v, want %v", model, got, ok, 1000*1e-5)
		}
	}
	if got, ok := p.TokenCost(context.Background(), "org", "gpt.4o", 1000, 0, "project"); ok {
		t.Errorf("gpt.4o borrowed a dashed rate: %v", got)
	}
}

// A provider that lists only the dotted spelling prices both spellings at its
// own rate, never at Anthropic's bare dashed one.
func TestTokenCost_DottedOnlyProviderKey(t *testing.T) {
	tbl, err := parseTable([]byte(`{
		"github_copilot/claude-opus-5.5": {"input_cost_per_token": 4e-6, "litellm_provider": "github_copilot"},
		"claude-opus-5-5": {"input_cost_per_token": 5e-6, "litellm_provider": "anthropic"}
	}`), false)
	if err != nil {
		t.Fatal(err)
	}
	p := New(tbl, nil)
	for _, model := range []string{"github_copilot/claude-opus-5.5", "github_copilot/claude-opus-5-5"} {
		if got, ok := p.TokenCost(observePricingContext(), "org", model, 1000, 0, "project"); !ok || !nearCost(got, 0.004) {
			t.Errorf("%s: got %v ok=%v, want 0.004", model, got, ok)
		}
	}
}

// OpenRouter traffic prices a dotted slug at the router's dashed entry before
// any direct-provider rate; direct traffic keeps the direct rate.
func TestOpenRouterTokenCost_DashedRouterKey(t *testing.T) {
	both, err := parseTable([]byte(`{
		"openrouter/anthropic/claude-sonnet-5-5": {"input_cost_per_token": 3e-6, "litellm_provider": "openrouter"},
		"claude-sonnet-5-5": {"input_cost_per_token": 2e-6, "litellm_provider": "anthropic"}
	}`), false)
	if err != nil {
		t.Fatal(err)
	}
	routerOnly, err := parseTable([]byte(`{
		"openrouter/anthropic/claude-sonnet-5-5": {"input_cost_per_token": 3e-6, "litellm_provider": "openrouter"}
	}`), false)
	if err != nil {
		t.Fatal(err)
	}
	ctx := observePricingContext()
	const slug = "anthropic/claude-sonnet-5.5"
	if got, ok := New(both, nil).OpenRouterTokenCost(ctx, "org", slug, 1000, 0, "project"); !ok || !nearCost(got, 0.003) {
		t.Errorf("router rate expected: got %v ok=%v, want 0.003", got, ok)
	}
	if got, ok := New(routerOnly, nil).OpenRouterTokenCost(ctx, "org", slug, 1000, 0, "project"); !ok || !nearCost(got, 0.003) {
		t.Errorf("router-only rate expected: got %v ok=%v, want 0.003", got, ok)
	}
	if got, ok := New(both, nil).TokenCost(ctx, "org", slug, 1000, 0, "project"); !ok || !nearCost(got, 0.002) {
		t.Errorf("direct rate expected: got %v ok=%v, want 0.002", got, ok)
	}
}

// OpenRouter traffic prefers the openrouter/<slug> entry over a provider-qualified
// direct entry (anthropic/<slug>) for both dotted and dashed spellings.
func TestOpenRouterTokenCost_PrefersRouterRateOverQualifiedDirectKey(t *testing.T) {
	tbl, err := parseTable([]byte(`{
		"openrouter/anthropic/claude-sonnet-5-5": {"input_cost_per_token": 3e-6, "litellm_provider": "openrouter"},
		"anthropic/claude-sonnet-5-5": {"input_cost_per_token": 2e-6, "litellm_provider": "anthropic"}
	}`), false)
	if err != nil {
		t.Fatal(err)
	}
	ctx := observePricingContext()
	p := New(tbl, nil)
	for _, slug := range []string{"anthropic/claude-sonnet-5.5", "anthropic/claude-sonnet-5-5"} {
		if got, ok := p.OpenRouterTokenCost(ctx, "org", slug, 1000, 0, "project"); !ok || !nearCost(got, 0.003) {
			t.Errorf("OpenRouterTokenCost(%s): got %v ok=%v, want 0.003", slug, got, ok)
		}
		if got, ok := p.TokenCost(ctx, "org", slug, 1000, 0, "project"); !ok || !nearCost(got, 0.002) {
			t.Errorf("TokenCost(%s): got %v ok=%v, want 0.002", slug, got, ok)
		}
	}
}

// Outside Observe, custom-rate overrides on provider-prefixed catalogue aliases
// use per-million units (matching Django), while uncatalogued models keep
// legacy per-thousand units.
func TestTokenCost_CustomOverrideProviderAliasPerMillionOutsideObserve(t *testing.T) {
	tbl, err := parseTable([]byte(`{
		"claude-sonnet-5-5": {"input_cost_per_token": 2e-6, "output_cost_per_token": 1e-5, "litellm_provider": "anthropic"}
	}`), false)
	if err != nil {
		t.Fatal(err)
	}
	p := New(tbl, NewCustomPricing(&fakeDB{rows: map[[3]string]fakeRow{
		{"org", "anthropic/claude-sonnet-5-5", "workspace"}: {in: 5, out: 25},
		{"org", "anthropic/claude-sonnet-5.5", "workspace"}: {in: 5, out: 25},
		{"org", "custom-uncatalogued", "workspace"}:         {in: 5, out: 25},
	}}, time.Hour, slog.Default()))
	ctx := observePricingContext()
	for _, model := range []string{"anthropic/claude-sonnet-5-5", "anthropic/claude-sonnet-5.5"} {
		if got, ok := p.TokenCost(ctx, "org", model, 1_000_000, 1_000_000, "experiment"); !ok || !nearCost(got, 30.0) {
			t.Errorf("%s: got %v ok=%v, want 30.0 (per-million)", model, got, ok)
		}
	}
	if got, ok := p.TokenCost(ctx, "org", "custom-uncatalogued", 1_000_000, 1_000_000, "experiment"); !ok || !nearCost(got, 30000.0) {
		t.Errorf("custom-uncatalogued: got %v ok=%v, want 30000.0 (per-thousand)", got, ok)
	}
}

func TestTokenCost_CustomScheduledPriceAtSpanTime(t *testing.T) {
	t0 := time.Date(2026, 4, 1, 0, 0, 0, 0, time.UTC)
	t1 := t0.Add(2 * time.Hour)
	db := &fakeDB{rows: map[[3]string]fakeRow{
		{"org", "acme-scheduled", "workspace"}: {
			in:    1,
			out:   2,
			froms: []time.Time{t0, t1},
			ins:   []float64{1, 100},
			outs:  []float64{2, 200},
		},
	}}
	p := newTestPricer(t, db)
	beforeCtx := WithPricedAt(observePricingContext(), t0.Add(time.Minute))
	afterCtx := WithPricedAt(observePricingContext(), t1.Add(time.Minute))

	if got, ok := p.TokenCost(beforeCtx, "org", "acme-scheduled", 1_000_000, 0, "project"); !ok || !nearCost(got, 1.0) {
		t.Fatalf("before effective_from: got %v ok=%v, want 1.0", got, ok)
	}
	if got, ok := p.TokenCost(afterCtx, "org", "acme-scheduled", 1_000_000, 0, "project"); !ok || !nearCost(got, 100.0) {
		t.Fatalf("after effective_from: got %v ok=%v, want 100.0", got, ok)
	}
}
