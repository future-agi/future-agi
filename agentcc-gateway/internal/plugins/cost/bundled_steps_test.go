package cost

import (
	"context"
	_ "embed"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// listed_steps.json is OpenRouter's price of each model with price steps that
// has a bundled endpoint with a price of its own (23 December 2026).
//
//go:embed testdata/listed_steps.json
var listedSteps []byte

// bundledStepCalls are the calls bundled_step_charges.tsv has a column for.
var bundledStepCalls = []struct {
	usage models.Usage
	at    time.Time
}{
	{models.Usage{PromptTokens: 1000, CompletionTokens: 100}, time.Date(2026, 12, 20, 12, 0, 0, 0, time.UTC)},    // short, Sunday
	{models.Usage{PromptTokens: 300000, CompletionTokens: 1000}, time.Date(2026, 12, 20, 12, 0, 0, 0, time.UTC)}, // long, Sunday
	{models.Usage{PromptTokens: 1000, CompletionTokens: 100}, time.Date(2026, 12, 21, 7, 0, 0, 0, time.UTC)},     // short, Monday 07:00
	{models.Usage{PromptTokens: 300000, CompletionTokens: 1000}, time.Date(2026, 12, 21, 7, 0, 0, 0, time.UTC)},  // long, Monday 07:00
}

// Calls that report no cost, on every bundled endpoint of those models. A row
// is the endpoint, then its charges in micros. The number is what the gateway
// charged before it read price steps; "before>now" marks the calls that a step
// of the endpoint's own listed price applies to. An endpoint with a price of
// its own has no such mark: the list does not show its steps.
func TestBundledEndpointChargesWithoutAReportedCost(t *testing.T) {
	u := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/models" {
			http.NotFound(w, r)
			return
		}
		w.Write(listedSteps)
	}))
	defer u.Close()
	sources := []catalog.Source{{ProviderID: "or", Type: catalog.SourceOpenRouter, URL: u.URL + "/api/v1/models"}}
	store := catalog.NewStore()
	catalog.Seed(store, sources)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	catalog.NewRefresher(ctx, store, sources, nil).RefreshModels("or")

	got := map[string][]string{}
	for _, m := range store.Load().Snapshots()[0].Sorted() {
		for _, e := range m.Endpoints {
			card := e.Prices.Card(e.PriceTiers)
			for _, call := range bundledStepCalls {
				a := &models.Attempt{Provider: "openrouter", CredentialType: models.CredentialManaged, StartedAt: call.at}
				micros, _, _, _, ok := PriceAttempt(a, &call.usage, card, 0, 0)
				if !ok {
					t.Fatalf("%s has no price", e.ID)
				}
				got[e.ID] = append(got[e.ID], fmt.Sprint(micros))
			}
		}
	}
	table, err := os.ReadFile("testdata/bundled_step_charges.tsv")
	if err != nil {
		t.Fatal(err)
	}
	rows, marked := strings.Split(strings.TrimSpace(string(table)), "\n"), 0
	for _, row := range rows {
		cells := strings.Split(row, "\t")
		if len(got[cells[0]]) != len(cells)-1 {
			t.Errorf("%s has %d charges", cells[0], len(got[cells[0]]))
			continue
		}
		for i, cell := range cells[1:] {
			want, now, changed := strings.Cut(cell, ">")
			if changed {
				want, marked = now, marked+1
			}
			if got[cells[0]][i] != want {
				t.Errorf("%s call %d: charged %s, want %s", cells[0], i, got[cells[0]][i], cell)
			}
		}
	}
	if len(rows) != len(got) || marked == 0 {
		t.Errorf("%d rows for %d endpoints, %d marked", len(rows), len(got), marked)
	}
}
