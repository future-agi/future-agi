package inclusive

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestBound_TranslatedMessagesReasoningEffort(t *testing.T) {
	all, _, err := catalog.BundledOpenRouter()
	if err != nil {
		t.Fatal(err)
	}
	textListing := all["google/gemini-3.8-flash"]
	if textListing == nil {
		t.Fatal("missing google/gemini-3.8-flash listing")
	}
	textListing.InclusiveEnabled = true
	textPrice := textListing.InclusivePrice(catalog.SourceOpenRouter)

	genListing := all["google/lyria-3-pro-preview"]
	if genListing == nil {
		t.Fatal("missing google/lyria-3-pro-preview listing")
	}
	genListing.InclusiveEnabled = true
	genPrice := genListing.InclusivePrice(catalog.SourceOpenRouter)

	out := 64
	baseReq := &models.ChatCompletionRequest{
		Model:          "google/gemini-3.8-flash",
		TranslatedFrom: "anthropic",
		MaxTokens:      &out,
	}
	baseHold, err := Bound(baseReq, textPrice)
	if err != nil || baseHold <= 0 {
		t.Fatalf("base hold=(%d, %v), want positive hold", baseHold, err)
	}

	for _, level := range []string{"minimal", "low", "medium", "high"} {
		t.Run("translated_accepts_"+level, func(t *testing.T) {
			raw, _ := json.Marshal(level)
			req := &models.ChatCompletionRequest{
				Model:          "google/gemini-3.8-flash",
				TranslatedFrom: "anthropic",
				MaxTokens:      &out,
				Extra:          map[string]json.RawMessage{"reasoning_effort": raw},
			}
			hold, err := Bound(req, textPrice)
			if err != nil || hold != baseHold {
				t.Fatalf("hold=(%d, %v), want (%d, nil)", hold, err, baseHold)
			}
		})
	}

	rejected := []struct {
		name           string
		model          string
		price          *models.InclusivePrice
		translatedFrom string
		extra          map[string]json.RawMessage
	}{
		{
			name:           "translated_other_string",
			model:          "google/gemini-3.8-flash",
			price:          textPrice,
			translatedFrom: "anthropic",
			extra:          map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"xhigh"`)},
		},
		{
			name:           "translated_uppercase",
			model:          "google/gemini-3.8-flash",
			price:          textPrice,
			translatedFrom: "anthropic",
			extra:          map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"LOW"`)},
		},
		{
			name:           "translated_padded",
			model:          "google/gemini-3.8-flash",
			price:          textPrice,
			translatedFrom: "anthropic",
			extra:          map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`" low "`)},
		},
		{
			name:           "translated_number",
			model:          "google/gemini-3.8-flash",
			price:          textPrice,
			translatedFrom: "anthropic",
			extra:          map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`1`)},
		},
		{
			name:           "translated_object",
			model:          "google/gemini-3.8-flash",
			price:          textPrice,
			translatedFrom: "anthropic",
			extra:          map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`{"level":"low"}`)},
		},
		{
			name:           "translated_null",
			model:          "google/gemini-3.8-flash",
			price:          textPrice,
			translatedFrom: "anthropic",
			extra:          map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`null`)},
		},
		{
			name:           "translated_other_extra_field",
			model:          "google/gemini-3.8-flash",
			price:          textPrice,
			translatedFrom: "anthropic",
			extra: map[string]json.RawMessage{
				"reasoning_effort": json.RawMessage(`"low"`),
				"custom_param":     json.RawMessage(`true`),
			},
		},
		{
			name:           "chat_not_translated",
			model:          "google/gemini-3.8-flash",
			price:          textPrice,
			translatedFrom: "",
			extra:          map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"low"`)},
		},
		{
			name:           "google_not_messages",
			model:          "google/gemini-3.8-flash",
			price:          textPrice,
			translatedFrom: "google",
			extra:          map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"low"`)},
		},
		{
			name:           "generation_listing_refused",
			model:          "google/lyria-3-pro-preview",
			price:          genPrice,
			translatedFrom: "anthropic",
			extra:          map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"low"`)},
		},
	}

	for _, tc := range rejected {
		t.Run(tc.name, func(t *testing.T) {
			req := &models.ChatCompletionRequest{
				Model:          tc.model,
				TranslatedFrom: tc.translatedFrom,
				MaxTokens:      &out,
				Extra:          tc.extra,
			}
			if hold, err := Bound(req, tc.price); err == nil {
				t.Fatalf("case %s accepted with hold=%d, want refusal error", tc.name, hold)
			}
		})
	}
}
