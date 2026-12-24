package admission

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// LongPrompt is set only when a price that starts at a prompt size makes the
// estimate higher, never for another reason that raises it.
func TestLongPromptIsOnlyThePriceForALongPrompt(t *testing.T) {
	const long = `{"min_prompt_tokens":4000,"prompt":"0.00003","completion":"0.00005"}`
	const night = `{"utc_start":100,"utc_end":101,"prompt":"0.00003","completion":"0.00005"}`
	priced := func(overrides string) string {
		return `{"prompt":"0.00001","completion":"0.00002","overrides":[` + overrides + `]}`
	}
	for _, tc := range []struct {
		name, pricing, content string
		want                   bool
	}{
		{"long prompt", priced(long), text(4500), true},
		{"short prompt", priced(long), text(3500), false},
		{"no price for a long prompt", `{"prompt":"0.00003","completion":"0.00005"}`, text(4500), false},
		{"time of day", priced(night), text(4500), false},
		{"short prompt, time of day", priced(long + "," + night), text(3500), false},
		{"both raise it to the same price", priced(long + "," + night), text(4500), false},
		{"a cheaper long price", priced(`{"min_prompt_tokens":4000,"prompt":"0.000001","completion":"0.000001"}`), text(4500), false},
		{"audio output", `{"prompt":"0.00001","completion":"0.00002","audio_output":"0.00005"}`, text(4500), false},
		{"a file can hold any size", priced(long), `[{"type":"file","file":{"file_id":"f"}}]`, true},
	} {
		if e := holdOn(t, tc.pricing, tc.content); !e.Priced || e.LongPrompt != tc.want {
			t.Errorf("%s: %+v, want LongPrompt %t", tc.name, e, tc.want)
		}
	}
}

// In a set, another endpoint can cost as much without a long prompt.
func TestLongPromptNeedsTheDearestEndpoint(t *testing.T) {
	dear := models.PriceCard{Prompt: 3e-5, Completion: 5e-5, Source: models.PriceSourceCatalog}
	stepped := models.PriceCard{Prompt: 1e-5, Completion: 2e-5, Source: models.PriceSourceCatalog,
		Steps: &models.PriceSteps{List: []models.PriceStep{{MinPromptTokens: 1000, Card: dear}}}}
	cheap := models.PriceCard{Prompt: 1e-6, Completion: 1e-6, Source: models.PriceSourceCatalog}
	for _, tc := range []struct {
		name  string
		other models.PriceCard
		want  bool
	}{{"a cheaper one beside it", cheap, true}, {"one that always costs as much", dear, false}} {
		out := 100
		rc := models.AcquireRequestContext()
		rc.Request = &models.ChatCompletionRequest{MaxTokens: &out, Messages: []models.Message{{Role: "user", Content: []byte(text(5000))}}}
		rc.Billing.EndpointSet = []models.EndpointRef{{Price: stepped}, {Price: tc.other}}
		if e := WorstCase(rc, "or", "acme/m", nil, 0, 4096); !e.Priced || e.LongPrompt != tc.want {
			t.Errorf("%s: %+v, want LongPrompt %t", tc.name, e, tc.want)
		}
		rc.Release()
	}
}

func TestLongPromptOfAnInclusiveCard(t *testing.T) {
	for _, tc := range []struct {
		name                         string
		stepInput, imageOut, content string
		want                         bool
	}{
		{"long prompt", "0.000003", "", text(4500), true},
		{"short prompt", "0.000003", "", text(500), false},
		{"no price for a long prompt", "", "", text(4500), false},
		{"dearer image output alone", "", "0.0001", text(4500), false},
		{"short prompt, dearer image output", "0.000003", "0.0001", text(500), false},
		{"long prompt, dearer image output", "0.000003", "0.0001", text(4500), true},
	} {
		rc, card := inclusiveRC(t)
		rc.Request.Messages[0].Content = []byte(tc.content)
		card.Inclusive.StepFrom, card.Inclusive.StepInput, card.Inclusive.ImageOutRate = 2000, tc.stepInput, tc.imageOut
		rc.Billing.ReservePrice = &card
		if e := WorstCase(rc, "openrouter", rc.Request.Model, nil, 0, 4096); !e.Priced || e.LongPrompt != tc.want {
			t.Errorf("%s: %+v, want LongPrompt %t", tc.name, e, tc.want)
		}
	}
}
