package cost

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	textAnswer  = `"content":"hi"`
	imageAnswer = `"content":[{"type":"text","text":"here"},{"type":"image_url","image_url":{"url":"data:image/png;base64,AAAA"}}]`
)

// imageLineRC is a BYOK chat request, "hi" unless parts are given, that
// provider answered with message, for 1,000 input and 100 output tokens.
func imageLineRC(t *testing.T, provider, model, message, parts string) *models.RequestContext {
	t.Helper()
	body := fmt.Sprintf(`{"model":%q,"choices":[{"index":0,"message":{"role":"assistant",%s},"finish_reason":"stop"}],"usage":{"prompt_tokens":1000,"completion_tokens":100,"total_tokens":1100}}`, model, message)
	var resp models.ChatCompletionResponse
	if err := json.Unmarshal([]byte(body), &resp); err != nil {
		t.Fatal(err)
	}
	if parts == "" {
		parts = `"hi"`
	}
	return &models.RequestContext{
		Model: model, Provider: provider, EndpointType: "chat", Response: &resp,
		Request:  &models.ChatCompletionRequest{Model: model, Messages: []models.Message{{Role: "user", Content: json.RawMessage(parts)}}},
		Metadata: map[string]string{"billing_mode": models.BillingModeBYOK},
		Timings:  map[string]time.Duration{},
	}
}

// Each model of the bundled list with an input token price that answers a
// chat, the image models with a price per output image among them, gets a cost
// for a call with no image in it, as its own provider and under its own name.
func TestEachListedChatModelPricesATextCall(t *testing.T) {
	p := bundledPlugin()
	checked, images, skipped := 0, 0, 0
	for key, m := range modeldb.BundledModels {
		draws := m.Mode == modeldb.ModeImageGeneration && m.Pricing.OutputPerImage > 0
		if m.Mode != modeldb.ModeChat && !draws {
			continue
		}
		if !(m.Pricing.InputPerToken > 0) {
			skipped++
			continue
		}
		checked++
		if draws {
			images++
		}
		rc := imageLineRC(t, m.Provider, key, textAnswer, "")
		p.ProcessResponse(context.Background(), rc)
		if rc.Metadata["cost"] == "" || rc.Metadata["cost_source"] == string(models.CostSourceUnpriced) {
			t.Errorf("%s: cost %q, source %q", key, rc.Metadata["cost"], rc.Metadata["cost_source"])
		}
	}
	t.Logf("%d models checked, %d of them image models; %d have no input token price", checked, images, skipped)
	if checked < 3800 || images < 25 {
		t.Error("the bundled list lost many of the models this test is for")
	}
}

// The listed models with a price per output image, at the token price their
// text answer is recorded at: $2 in and $12 out per million.
func TestAModelThatCanDrawIsRecordedAtItsTokenPrice(t *testing.T) {
	for _, model := range []string{"gemini-3.1-pro-preview", "gemini-3.1-pro-preview-customtools", "deep-research-pro-preview-12-2025"} {
		for _, name := range []string{model, "vertex_ai/" + model} {
			rc := imageLineRC(t, "vertex_ai", name, textAnswer, "")
			bundledPlugin().ProcessResponse(context.Background(), rc)
			if rc.Metadata["cost"] != "0.003200" {
				t.Errorf("%s: cost %q, want 0.003200", name, rc.Metadata["cost"])
			}
		}
	}
}

// A price per output image goes only when the answer is known to hold none.
func TestAnOutputImagePriceNeedsAnAnswerWithNoImage(t *testing.T) {
	const pro = "gemini-3.1-pro-preview" // $2 in, $12 out, and a price per output image
	const priced = "0.003200"
	set := func(f func(*models.RequestContext)) func(*models.RequestContext) { return f }
	media := func(m models.MediaEvidence) func(*models.RequestContext) {
		return func(rc *models.RequestContext) {
			rc.IsStream, rc.Response.Choices, rc.Response.Usage.Media = true, nil, &m
		}
	}
	for _, tc := range []struct {
		name, message string
		change        func(*models.RequestContext)
		want          string
	}{
		{"text", textAnswer, nil, priced},
		{"text parts", `"content":[{"type":"text","text":"hi"}]`, nil, priced},
		{"a tool call", `"content":null,"tool_calls":[{"id":"c","type":"function","function":{"name":"f","arguments":"{}"}}]`, nil, priced},
		{"an image part", imageAnswer, nil, ""},
		{"an image beside the text", textAnswer + `,"images":[{"type":"image_url","image_url":{"url":"https://img.test/1.png"}}]`, nil, ""},
		{"an image written into the text", `"content":"![image](data:image/png;base64,AAAA)"`, nil, ""},
		{"an image in the text, its slash escaped", `"content":"![image](data:image\/png;base64,AAAA)"`, nil, ""},
		{"an image in the text, in capitals", `"content":"DATA:IMAGE/PNG;base64,AAAA"`, nil, ""},
		{"an image in a text part", `"content":[{"type":"text","text":"data:image\/png;base64,AAAA"}]`, nil, ""},
		{"a part of an unknown kind", `"content":[{"type":"video"}]`, nil, ""},
		{"no answer kept", textAnswer, set(func(rc *models.RequestContext) { rc.Response.Choices = nil }), ""},
		{"a stream's text alone", textAnswer, set(func(rc *models.RequestContext) { rc.IsStream = true }), ""},
		{"a stream seen whole", "", media(models.MediaEvidence{Stream: true}), priced},
		{"a stream with an image", "", media(models.MediaEvidence{Stream: true, ObservedImageParts: 1}), ""},
		{"a stream with an unreadable image", "", media(models.MediaEvidence{Stream: true, InvalidImage: true}), ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if tc.message == "" {
				tc.message = textAnswer
			}
			rc := imageLineRC(t, "vertex_ai", pro, tc.message, "")
			if tc.change != nil {
				tc.change(rc)
			}
			bundledPlugin().ProcessResponse(context.Background(), rc)
			source := "catalogue"
			if tc.want == "" {
				source = "unpriced"
			}
			checkPriced(t, rc, tc.want, source, "")
		})
	}
}

// An image in the request costs its tokens, unless the model lists a price
// for it as well: that one is not dropped with the output image's.
func TestAnInputImageIsNotPricedByTokensWhenItHasItsOwnPrice(t *testing.T) {
	const picture = `[{"type":"text","text":"what is this?"},{"type":"image_url","image_url":{"url":"https://img.test/1.png"}}]`
	for _, tc := range []struct{ model, parts, want string }{
		{"gemini-3.1-pro-preview", picture, "0.003200"},
		{"deep-research-pro-preview-12-2025", "", "0.003200"},
		{"deep-research-pro-preview-12-2025", picture, ""}, // $0.0011 per input image
	} {
		rc := imageLineRC(t, "vertex_ai", tc.model, textAnswer, tc.parts)
		bundledPlugin().ProcessResponse(context.Background(), rc)
		if rc.Metadata["cost"] != tc.want {
			t.Errorf("%s, picture %v: cost %q, want %q", tc.model, tc.parts != "", rc.Metadata["cost"], tc.want)
		}
	}
}

// Before the call there is no answer, so the card a budget reads keeps the
// image price, and so does the card of an attempt that did not serve.
func TestTheCardKeepsAnOutputImagePriceWithoutAnAnswer(t *testing.T) {
	p := bundledPlugin()
	a := &models.Attempt{Provider: "vertex_ai", Model: "gemini-3.1-pro-preview", CredentialType: models.CredentialBYOK}
	answered := imageLineRC(t, a.Provider, a.Model, textAnswer, "")
	ahead := imageLineRC(t, a.Provider, a.Model, textAnswer, "")
	ahead.Response = nil
	for name, card := range map[string]func() (models.PriceCard, models.CostSource){
		"before the call":  func() (models.PriceCard, models.CostSource) { return p.cardFor(ahead, a, true, false, nil) },
		"a failed attempt": func() (models.PriceCard, models.CostSource) { return p.cardFor(answered, a, false, false, nil) },
		"a managed call":   func() (models.PriceCard, models.CostSource) { return p.cardFor(answered, a, true, true, nil) },
	} {
		if c, _ := card(); !(c.Image > 0) {
			t.Errorf("%s: card %+v lost its image price", name, c)
		}
	}
}

// The second price list is read by the same code: a model only it has, with
// a price per output image, prices a text call and not one with an image.
func TestSecondListWithAnOutputImagePrice(t *testing.T) {
	rate, image := 1e-6, 0.05
	second := modeldb.New(nil, map[string]modeldb.ModelOverride{
		"acme/draws": {Provider: "acme", Mode: "chat", Pricing: &modeldb.PricingOverride{InputPerToken: &rate, OutputPerToken: &rate, OutputPerImage: &image}},
	})
	for message, want := range map[string]string{textAnswer: "0.001100", imageAnswer: ""} {
		p := bundledPlugin()
		p.SetFallbackModelDB(func() *modeldb.ModelDB { return second })
		rc := imageLineRC(t, "acme", "draws", message, "")
		p.ProcessResponse(context.Background(), rc)
		if rc.Metadata["cost"] != want {
			t.Errorf("image %v: cost %q, want %q", strings.Contains(message, "image_url"), rc.Metadata["cost"], want)
		}
	}
}

// A model that only OpenRouter's list has, with prices beyond text, is not in
// the first price list, so a call its card cannot price is priced from the
// second one: a stream, whose answer may hold an image, and images made on the
// image endpoint. A card with a price per image alone was always an answer.
func TestSecondListHasAModelThatIsOnlyListed(t *testing.T) {
	rate, image := 1e-6, 0.05
	second := modeldb.New(nil, map[string]modeldb.ModelOverride{
		"acme/draws": {Provider: "acme", Mode: "chat", Pricing: &modeldb.PricingOverride{InputPerToken: &rate, OutputPerToken: &rate}},
		"draws":      {Provider: "acme", Mode: "image_generation", Pricing: &modeldb.PricingOverride{OutputPerImage: &image}},
	})
	listed := models.PriceCard{Prompt: 2e-6, Completion: 2e-6, Image: 2e-6, ImagePerToken: true, Source: models.PriceSourceCatalog}
	beyondText := listed
	beyondText.Audio = 2e-6
	for name, tt := range map[string]struct {
		card          models.PriceCard
		stream, image string
	}{
		"price per audio token": {beyondText, "0.001100", "0.100000"},
		"price per image alone": {listed, "", "0.100000"},
	} {
		t.Run(name, func(t *testing.T) {
			var db atomic.Pointer[modeldb.ModelDB]
			modeldb.NewCatalogue(&db, nil).SetManaged(map[string]*modeldb.ModelInfo{"acme/draws": {Provider: "acme", Mode: modeldb.ModeChat,
				Pricing: modeldb.PricingInfo{InputPerToken: 2e-6, OutputPerToken: 2e-6, InputPerImage: 2e-6}}})
			p := New(true, db.Load, nil, nil)
			p.SetPricer(NewPricer(db.Load, fixedLookup(tt.card)))
			p.SetFallbackModelDB(func() *modeldb.ModelDB { return second })

			rc := imageLineRC(t, "acme", "draws", textAnswer, "")
			rc.IsStream = true
			rc.Response.Choices = nil // a stream leaves its usage alone
			p.ProcessResponse(context.Background(), rc)
			if rc.Metadata["cost"] != tt.stream {
				t.Errorf("a stream cost %q from %s, want %q", rc.Metadata["cost"], rc.Metadata["cost_source"], tt.stream)
			}

			rc = modalityRC("image", "draws")
			rc.Provider = "acme"
			rc.ImageRequest = &models.ImageRequest{Model: "draws"}
			rc.ImageResponse = &models.ImageResponse{Data: make([]models.ImageData, 2)}
			p.ProcessResponse(context.Background(), rc)
			if rc.Metadata["cost"] != tt.image {
				t.Errorf("two images cost %q from %s, want %q", rc.Metadata["cost"], rc.Metadata["cost_source"], tt.image)
			}
		})
	}
}
