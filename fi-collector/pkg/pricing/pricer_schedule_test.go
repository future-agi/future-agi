package pricing

import (
	"context"
	"fmt"
	"log/slog"
	"testing"
	"time"
)

var (
	lastSecond2026  = time.Date(2026, 12, 31, 23, 59, 59, 0, time.UTC)
	firstSecond2027 = time.Date(2027, 1, 1, 0, 0, 0, 0, time.UTC)
)

// 1000 prompt and 500 completion tokens at the Gemini 3.x Flash rows.
const (
	cost2026 = 1000*7.5e-07 + 500*3.75e-06
	cost2027 = 1000*1.5e-06 + 500*7.5e-06
)

func embeddedPricer(t *testing.T) *Pricer {
	t.Helper()
	tbl, err := LoadTable("")
	if err != nil {
		t.Fatal(err)
	}
	return New(tbl, nil)
}

func atTime(at time.Time) context.Context {
	return WithPricedAt(context.Background(), at)
}

func freezeClock(t *testing.T, at time.Time) {
	t.Helper()
	old := clock
	clock = func() time.Time { return at }
	t.Cleanup(func() { clock = old })
}

func TestTokenCostDatesEveryScheduledLookup(t *testing.T) {
	p := embeddedPricer(t)
	cases := []struct {
		name, model string
		priced      bool
	}{
		{"the exact gemini key", "gemini/gemini-3.7-flash", true},
		{"the exact bare key", "gemini-3.7-flash", true},
		{"a vertex_ai prefix, which is an exact key", "vertex_ai/gemini-3.7-flash", true},
		{"a vertex_ai prefix on 3.6", "vertex_ai/gemini-3.6-flash", true},
		{"a provider prefix that resolves to the bare key", "vertex_ai-language-models/gemini-3.7-flash", true},
		// The table has no models/ key and nothing strips the prefix, so the
		// name is not priced at either instant.
		{"a models/ name", "models/gemini-3.7-flash", false},
	}
	for _, tc := range cases {
		for _, via := range []string{"TokenCost", "OpenRouterTokenCost"} {
			for at, want := range map[time.Time]float64{lastSecond2026: cost2026, firstSecond2027: cost2027} {
				t.Run(fmt.Sprintf("%s %s %s", tc.name, via, at.Format(time.RFC3339)), func(t *testing.T) {
					f := p.TokenCost
					if via == "OpenRouterTokenCost" {
						f = p.OpenRouterTokenCost
					}
					got, ok := f(atTime(at), "", tc.model, 1000, 500, "project")
					if ok != tc.priced {
						t.Fatalf("priced = %v, want %v (cost %v)", ok, tc.priced, got)
					}
					if tc.priced && !nearCost(got, want) {
						t.Fatalf("cost = %v, want %v", got, want)
					}
				})
			}
		}
	}
}

func TestTokenCostLeavesUnscheduledModelsAlone(t *testing.T) {
	p := embeddedPricer(t)
	tbl := p.table.Load()
	for _, model := range []string{
		"gpt-4o",
		"openrouter/google/gemini-3.7-flash",
		"gemini/gemini-3.8-flash-tts",
		"vertex_ai/gemini-3.8-flash-tts",
		"gemini-3.8-flash-cyber",
		"github_copilot/gemini-3.7-flash",
		"aihubmix/gemini-3.7-flash",
	} {
		want, ok := tbl.prices[model]
		if !ok {
			t.Fatalf("%s is missing from the embedded table", model)
		}
		expected := 1000*want.InputCostPerToken + 500*want.OutputCostPerToken
		for _, at := range []time.Time{lastSecond2026, firstSecond2027} {
			got, ok := p.TokenCost(atTime(at), "", model, 1000, 500, "project")
			if !ok || !nearCost(got, expected) {
				t.Errorf("%s at %s = %v ok=%v, want the table's %v", model, at.Format(time.RFC3339), got, ok, expected)
			}
		}
	}
}

func TestTokenCostWithoutAPricedAtTimeUsesTheClock(t *testing.T) {
	p := embeddedPricer(t)
	for clockAt, want := range map[time.Time]float64{lastSecond2026: cost2026, firstSecond2027: cost2027} {
		freezeClock(t, clockAt)
		got, ok := p.TokenCost(context.Background(), "", "gemini/gemini-3.7-flash", 1000, 500, "project")
		if !ok || !nearCost(got, want) {
			t.Errorf("clock %s: cost = %v ok=%v, want %v", clockAt.Format(time.RFC3339), got, ok, want)
		}
	}
	// The context's time wins over the clock.
	freezeClock(t, firstSecond2027)
	got, _ := p.TokenCost(atTime(lastSecond2026), "", "gemini/gemini-3.7-flash", 1000, 500, "project")
	if !nearCost(got, cost2026) {
		t.Errorf("a time in the context lost to the clock: %v", got)
	}
}

func TestPricedAtRoundTrips(t *testing.T) {
	if _, ok := PricedAtFrom(context.Background()); ok {
		t.Fatal("an empty context carries a time")
	}
	got, ok := PricedAtFrom(atTime(firstSecond2027))
	if !ok || !got.Equal(firstSecond2027) {
		t.Fatalf("PricedAtFrom = %v ok=%v", got, ok)
	}
}

// aliasTable has Claude keys the alias lookups resolve to, and a schedule on
// each: the date applies to the key the alias reached, not the name asked for.
func aliasTable(t *testing.T) *Table {
	t.Helper()
	tbl, err := parseTable([]byte(`{
		"claude-sonnet-5.5": {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6, "litellm_provider": "anthropic"},
		"openrouter/anthropic/claude-haiku-5-5": {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6, "litellm_provider": "openrouter"},
		"claude-opus-5-5": {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6, "litellm_provider": "anthropic"}
	}`), false)
	if err != nil {
		t.Fatal(err)
	}
	sched, err := parseSchedule([]byte(`{"_about":"x","models":{
		"claude-sonnet-5.5": [` + row("2026-01-01T00:00:00Z") + `,` + newRow("2027-01-01T00:00:00Z") + `],
		"openrouter/anthropic/claude-haiku-5-5": [` + row("2026-01-01T00:00:00Z") + `,` + newRow("2027-01-01T00:00:00Z") + `],
		"claude-opus-5-5": [` + row("2026-01-01T00:00:00Z") + `,` + newRow("2027-01-01T00:00:00Z") + `]
	}}`))
	if err != nil {
		t.Fatal(err)
	}
	tbl.sched = sched
	return tbl
}

// newRow is goodRow with the input and output prices doubled.
func newRow(from string) string {
	return fmt.Sprintf(`{"from":%q,"input_cost_per_token":2e-06,"output_cost_per_token":4e-06,"cache_read_input_token_cost":1e-07,"output_cost_per_reasoning_token":2e-06,"input_cost_per_token_batches":5e-07,"output_cost_per_token_batches":1e-06,"cache_read_input_token_cost_batches":5e-08}`, from)
}

func TestTokenCostDatesTheKeyAnAliasResolvedTo(t *testing.T) {
	p := New(aliasTable(t), nil)
	// 1000 in, 500 out: 2026 row 1e-6/2e-6, 2027 row 2e-6/4e-6.
	const c2026, c2027 = 1000*1e-6 + 500*2e-6, 1000*2e-6 + 500*4e-6
	cases := []struct {
		name       string
		model      string
		openRouter bool
	}{
		{"a dashed name reaching a dotted key", "claude-sonnet-5-5", false},
		{"a dotted router slug reaching a dashed router key", "anthropic/claude-haiku-5.5", true},
		{"a dotted provider-prefixed name reaching a dashed key", "anthropic/claude-opus-5.5", false},
	}
	for _, tc := range cases {
		for at, want := range map[time.Time]float64{lastSecond2026: c2026, firstSecond2027: c2027} {
			t.Run(tc.name+" "+at.Format(time.RFC3339), func(t *testing.T) {
				f := p.TokenCost
				if tc.openRouter {
					f = p.OpenRouterTokenCost
				}
				got, ok := f(atTime(at), "", tc.model, 1000, 500, "project")
				if !ok || !nearCost(got, want) {
					t.Fatalf("cost = %v ok=%v, want %v", got, ok, want)
				}
			})
		}
	}
}

func TestScheduleSurvivesACatalogueSync(t *testing.T) {
	// The fetched catalogue prices the scheduled key at a rate of its own.
	body := tableJSON(60, 1e-6)
	body = withEntry(body, "gemini/gemini-3.7-flash",
		`{"litellm_provider":"gemini","input_cost_per_token":9e-6,"output_cost_per_token":9e-6}`)
	f := newFakeCatalogue(t, body)
	// The starting table is the size a fetch is checked against, with the
	// scheduled key at the rate the schedule's first row also states.
	start := tableJSON(100, 1e-6)
	start = withEntry(start, "gemini/gemini-3.7-flash",
		`{"litellm_provider":"gemini","input_cost_per_token":7.5e-07,"output_cost_per_token":3.75e-06}`)
	base, err := parseTable([]byte(start), false)
	if err != nil {
		t.Fatal(err)
	}
	p := New(base, nil)
	s := NewSyncer(p, base, f.URL, time.Hour, slog.Default())

	s.syncOnce(context.Background(), time.Second)

	if got := p.table.Load().prices["gemini/gemini-3.7-flash"].InputCostPerToken; got != 9e-6 {
		t.Fatalf("the sync did not replace the table's entry (input %v)", got)
	}
	for at, want := range map[time.Time]float64{lastSecond2026: cost2026, firstSecond2027: cost2027} {
		got, ok := p.TokenCost(atTime(at), "", "gemini/gemini-3.7-flash", 1000, 500, "project")
		if !ok || !nearCost(got, want) {
			t.Errorf("after a sync, %s: cost = %v ok=%v, want the row's %v", at.Format(time.RFC3339), got, ok, want)
		}
	}
}

func TestAZeroPricedAtTimeUsesTheClock(t *testing.T) {
	p := embeddedPricer(t)
	freezeClock(t, firstSecond2027)
	got, ok := p.TokenCost(atTime(time.Time{}), "", "gemini/gemini-3.7-flash", 1000, 500, "project")
	if !ok || !nearCost(got, cost2027) {
		t.Fatalf("a zero time in the context: cost = %v ok=%v, want the clock's %v", got, ok, cost2027)
	}
}
