package cost

import (
	"fmt"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestChargeByStepAndLine(t *testing.T) {
	charge := func(pricing string, u *models.Usage, at time.Time) (owned int64) {
		t.Helper()
		all, err := catalog.ParseOpenRouter([]byte(fmt.Sprintf(`{"data":[{"id":"acme/m","pricing":%s}]}`, pricing)))
		if err != nil {
			t.Fatal(err)
		}
		store := catalog.NewStore()
		store.Put(&catalog.Snapshot{ProviderID: "openrouter", CatalogSource: catalog.SourceOpenRouter, Models: all})
		card, ok := store.PriceCard("openrouter", "acme/m", "")
		if !ok {
			t.Fatalf("no card for %s", pricing)
		}
		a := &models.Attempt{Provider: "openrouter", CredentialType: models.CredentialManaged, StartedAt: at}
		micros, _, _, source, ok := PriceAttempt(a, u, card, 0, 0)
		owned, _, _, _, ownedOK := PriceOwnedAttempt(a, u, card, 0, 0)
		if !ok || !ownedOK || owned != micros {
			t.Errorf("%s: %d (%s, %t), owned %d (%t)", pricing, micros, source, ok, owned, ownedOK)
		}
		return micros
	}
	noon := time.Date(2026, 12, 21, 12, 0, 0, 0, time.UTC)
	const size = `{"prompt":"0.000001","completion":"0.000002","overrides":[{"min_prompt_tokens":272000,"prompt":"0.000002","completion":"0.000003"}]}`
	const night = `{"prompt":"0.000001","completion":"0.000002","overrides":[{"utc_start":2300,"utc_end":100,"prompt":"0.000002","completion":"0.000003"}]}`
	const region = `{"prompt":"0.000001","completion":"0.000002","overrides":[{"region":"eu","prompt":"0.000002","completion":"0.000003"}]}`
	const video = `{"prompt":"0.000001","completion":"0.000002","video":"0.1","overrides":[{"min_prompt_tokens":50,"video":"0.2","prompt":"0.000002","completion":"0.000003"}]}`
	const lines = `{"prompt":"0.000001","completion":"0.000002","input_cache_write":"0.00000125","input_cache_write_1h":"0.000003","audio":"0.00001","input_cache_read":"0.0000001","input_audio_cache":"0.000005","audio_output":"0.00002","image_output":"0.00003"}`
	reported := 0.5
	for _, tc := range []struct {
		name, pricing string
		usage         models.Usage
		at            time.Time
		want          int64
	}{
		{"at the threshold", size, models.Usage{PromptTokens: 272000, CompletionTokens: 10}, noon, 272020},
		{"above the threshold", size, models.Usage{PromptTokens: 272001, CompletionTokens: 10}, noon, 544032},
		{"outside the window", night, models.Usage{PromptTokens: 100, CompletionTokens: 10}, noon, 120},
		{"inside the window", night, models.Usage{PromptTokens: 100, CompletionTokens: 10}, noon.Add(12*time.Hour + 30*time.Minute), 230},
		{"unknown condition", region, models.Usage{PromptTokens: 100, CompletionTokens: 10}, noon, 120},
		{"unknown price line in a step", video, models.Usage{PromptTokens: 100, CompletionTokens: 10}, noon, 230},
		{"one hour cache write", lines, models.Usage{PromptTokens: 1000, PromptDetails: models.PromptTokensDetails{CacheWriteTokens: 500},
			CacheCreation: &models.CacheCreation{FiveMinuteTokens: 100, OneHourTokens: 400}}, noon, 500 + 125 + 1200},
		{"audio and image tokens", lines, models.Usage{PromptTokens: 1000, CompletionTokens: 100,
			PromptDetails:     models.PromptTokensDetails{AudioTokens: 400},
			CompletionDetails: models.CompletionTokensDetails{AudioTokens: 50, ImageTokens: 20}}, noon, 600 + 4000 + 60 + 1000 + 600},
		{"audio that must have been cached", lines, models.Usage{PromptTokens: 1000,
			PromptDetails: models.PromptTokensDetails{CachedTokens: 900, AudioTokens: 400}}, noon, 100*10 + 300*5 + 60},
		{"audio that fits in the uncached part", lines, models.Usage{PromptTokens: 1000,
			PromptDetails: models.PromptTokensDetails{CachedTokens: 500, AudioTokens: 400}}, noon, 400*10 + 100 + 50},
		{"a reported cost wins", size, models.Usage{PromptTokens: 300000, Cost: &reported}, noon, 500000},
	} {
		if got := charge(tc.pricing, &tc.usage, tc.at); got != tc.want {
			t.Errorf("%s: %d micros, want %d", tc.name, got, tc.want)
		}
	}
}

func TestScaleCardScalesEveryStep(t *testing.T) {
	card := catalog.Prices{Prompt: 1, Audio: 2}.Card([]catalog.PriceTier{{MinPromptTokens: 5, Prices: catalog.Prices{Prompt: 3}}})
	scaled := scaleCard(card, 2)
	if scaled.Prompt != 2 || scaled.Audio != 4 || scaled.Steps.List[0].Card.Prompt != 6 || card.Steps.List[0].Card.Prompt != 3 {
		t.Errorf("scaled = %+v, original step = %+v", scaled, card.Steps.List[0])
	}
}
