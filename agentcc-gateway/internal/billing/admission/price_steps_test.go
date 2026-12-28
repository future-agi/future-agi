package admission

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// holdOn is the hold of one user message on a model that OpenRouter lists at
// pricing, through the pinned card, the model price and an endpoint set.
func holdOn(t *testing.T, pricing, content string) Estimate {
	t.Helper()
	const id = "acme/m:free"
	all, err := catalog.ParseOpenRouter([]byte(fmt.Sprintf(`{"data":[{"id":%q,"pricing":%s}]}`, id, pricing)))
	if err != nil {
		t.Fatal(err)
	}
	store := catalog.NewStore()
	store.Put(&catalog.Snapshot{ProviderID: "or", CatalogSource: catalog.SourceOpenRouter, Models: all})
	out := 100
	rc := models.AcquireRequestContext()
	t.Cleanup(rc.Release)
	rc.Request = &models.ChatCompletionRequest{Model: id, MaxTokens: &out,
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(content)}}}
	e := WorstCase(rc, "or", id, store.PriceCard, 0, 4096)
	if card, ok := store.PriceCard("or", id, ""); ok {
		rc.Billing.ReservePrice = &card
		if pinned := WorstCase(rc, "or", id, nil, 0, 4096); pinned.Micros != e.Micros || pinned.Priced != e.Priced {
			t.Errorf("pinned card: %+v, model price: %+v", pinned, e)
		}
		rc.Billing.EndpointSet = []models.EndpointRef{{Price: card}}
		if set := WorstCase(rc, "or", id, nil, 0, 4096); set.Micros != e.Micros || set.Priced != e.Priced {
			t.Errorf("endpoint set: %+v, model price: %+v", set, e)
		}
	}
	return e
}

func text(n int) string { return `"` + strings.Repeat("word ", n/5) + `"` }

func TestHoldUsesTheStepThePromptCanReach(t *testing.T) {
	const base, high = `{"prompt":"0.00001","completion":"0.00002"}`, `{"prompt":"0.00003","completion":"0.00005"}`
	const stepped = `{"prompt":"0.00001","completion":"0.00002","overrides":[
		{"min_prompt_tokens":4000,"prompt":"0.00003","completion":"0.00005"},
		{"min_prompt_tokens":9000,"prompt":"0.000001","completion":"0.000001"}]}`
	for _, tc := range []struct {
		name, content, as string
	}{
		{"a small call is held as before", `"hello"`, base},
		{"below the step", text(3500), base},
		{"above the step", text(4500), high},
		{"never the cheaper step", text(12000), high},
		{"a file can hold any size", `[{"type":"file","file":{"file_id":"f"}}]`, high},
	} {
		got, want := holdOn(t, stepped, tc.content), holdOn(t, tc.as, tc.content)
		if !got.Priced || got.Micros == 0 || got.Micros != want.Micros {
			t.Errorf("%s: %+v, want %d micros", tc.name, got, want.Micros)
		}
	}
	// The hour of the call is not known when it is held.
	night := `{"prompt":"0.00001","completion":"0.00002","overrides":[{"utc_start":100,"utc_end":101,"prompt":"0.00003","completion":"0.00005"}]}`
	if got, want := holdOn(t, night, `"hello"`), holdOn(t, high, `"hello"`); got.Micros != want.Micros {
		t.Errorf("time step held at %d, want the dearest %d", got.Micros, want.Micros)
	}
	region := `{"prompt":"0.00001","completion":"0.00002","overrides":[{"region":"eu","prompt":"0.00003","completion":"0.00005"}]}`
	if got, want := holdOn(t, region, `"hello"`), holdOn(t, high, `"hello"`); got.Micros != want.Micros {
		t.Errorf("step with an unknown condition held at %d, want the dearest %d", got.Micros, want.Micros)
	}
	audio := `{"prompt":"0.00003","completion":"0.00002","audio_output":"0.00005"}`
	if got, want := holdOn(t, audio, `"hello"`), holdOn(t, high, `"hello"`); got.Micros != want.Micros {
		t.Errorf("audio output held at %d, want %d", got.Micros, want.Micros)
	}
}

// With no known charge there is nothing to hold, so the call is not priced at
// all; next to a known charge the hold is positive.
func TestUnknownPriceLineIsNeverHeldAtZero(t *testing.T) {
	if e := holdOn(t, `{"prompt":"0","completion":"0","video":"0.01"}`, `"hello"`); e.Priced || !e.Unpriced {
		t.Errorf("only an unknown charge: %+v, want unpriced", e)
	}
	if e := holdOn(t, `{"prompt":"0","completion":"0.000002","video":"0.01"}`, `"hello"`); !e.Priced || e.Micros <= 0 {
		t.Errorf("an unknown charge next to a known one: %+v, want a positive hold", e)
	}
	if e := holdOn(t, `{"prompt":"0","completion":"0"}`, `"hello"`); !e.Priced || e.Micros != 0 {
		t.Errorf("a free offering: %+v, want a zero hold", e)
	}
}

// On an own key a prompt size is compared with the gateway's own count, for a
// card alone and in a set. The hour of the call is as unknown as on credits.
func TestOwnKeyEstimateUsesTheGatewaysCount(t *testing.T) {
	out, dear := 100, models.PriceCard{Prompt: 3e-5, Completion: 5e-5}
	estimate := func(step models.PriceStep, content string, ownKey bool) int64 {
		card := models.PriceCard{Prompt: 1e-5, Completion: 2e-5, OwnKey: ownKey, Source: models.PriceSourceCatalog}
		step.Card = dear
		card.Steps = &models.PriceSteps{List: []models.PriceStep{step}}
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.Request = &models.ChatCompletionRequest{MaxTokens: &out, Messages: []models.Message{{Role: "user", Content: json.RawMessage(content)}}}
		rc.Billing.ReservePrice = &card
		one := WorstCase(rc, "or", "acme/m", nil, 0, 4096)
		rc.Billing.EndpointSet = []models.EndpointRef{{Price: card}}
		if set := WorstCase(rc, "or", "acme/m", nil, 0, 4096); set.Micros != one.Micros {
			t.Errorf("endpoint set: %d, card alone: %d", set.Micros, one.Micros)
		}
		return one.Micros
	}
	long, night := models.PriceStep{MinPromptTokens: 2000}, models.PriceStep{UTCStart: 100, UTCEnd: 101}
	const file = `[{"type":"file","file":{"file_id":"f"}}]`
	for _, tc := range []struct {
		name, content string
		step          models.PriceStep
		raised        bool
	}{
		{"more bytes than the size", text(5000), long, false},
		{"more tokens than the size", text(10000), long, true},
		{"a file", file, long, false},
		{"time of day", `"hello"`, night, true},
	} {
		normal, dearest := estimate(models.PriceStep{MinPromptTokens: 1 << 40}, tc.content, true), estimate(models.PriceStep{}, tc.content, true)
		want := normal
		if tc.raised {
			want = dearest
		}
		if got := estimate(tc.step, tc.content, true); got != want {
			t.Errorf("%s: %d on an own key, want %d", tc.name, got, want)
		}
		if got := estimate(tc.step, tc.content, false); got != dearest {
			t.Errorf("%s: %d on credits, want %d", tc.name, got, dearest)
		}
	}
}
