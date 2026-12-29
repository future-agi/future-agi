package cost_test

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

type chatProvider interface {
	ChatCompletion(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error)
	StreamChatCompletion(context.Context, *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error)
}

// Anthropic states how many cache writes live 5 minutes and how many an hour.
// Each case serves its response body to the real adapter and prices what the
// adapter returns. The prices are Anthropic's published ones.
func TestClaudeCacheWritesArePricedByLifetime(t *testing.T) {
	t.Parallel()
	const input = `"input_tokens":1000,"cache_read_input_tokens":50000,"cache_creation_input_tokens":20000`
	split := func(fiveMinute, oneHour int) string {
		return fmt.Sprintf(`,"cache_creation":{"ephemeral_5m_input_tokens":%d,"ephemeral_1h_input_tokens":%d}`, fiveMinute, oneHour)
	}
	body := func(cache string) string {
		return `{"id":"m","type":"message","role":"assistant","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{` + input + cache + `,"output_tokens":1000}}`
	}
	stream := func(start, delta string) string {
		return `data: {"type":"message_start","message":{"id":"m","type":"message","role":"assistant","content":[],"usage":{` + input + start + `,"output_tokens":1}}}` + "\n\n" +
			`data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1000` + delta + `}}` + "\n\n" +
			`data: {"type":"message_stop"}` + "\n\n"
	}
	for _, m := range []struct {
		model string
		// USD per million tokens.
		input, read, fiveMinute, oneHour, output float64
	}{
		{"claude-opus-5-5", 4, 0.20, 5, 8, 20},
		{"claude-fable-5-2", 8, 0.20, 10, 16, 40},
		{"claude-haiku-5-5", 0.10, 0.01, 0.125, 0.20, 0.50},
		{"claude-opus-4-5", 5, 0.50, 6.25, 10, 25},
		{"claude-sonnet-4-6", 3, 0.30, 3.75, 6, 15},
	} {
		for _, tc := range []struct {
			name, body string
			stream     bool
			oneHour    int
		}{
			{name: "5-minute", body: body(split(20000, 0))},
			{name: "1-hour", body: body(split(0, 20000)), oneHour: 20000},
			{name: "both lifetimes", body: body(split(5000, 15000)), oneHour: 15000},
			{name: "no split", body: body("")},
			{name: "split is null", body: body(`,"cache_creation":null`)},
			{name: "split is a number", body: body(`,"cache_creation":0`)},
			{name: "split is text", body: body(`,"cache_creation":"none"`)},
			{name: "split has a fraction", body: body(`,"cache_creation":{"ephemeral_1h_input_tokens":0.5}`)},
			{name: "stream, split only at the start", stream: true, body: stream(split(0, 20000), ""), oneHour: 20000},
			{name: "stream, split only at the end", stream: true, body: stream("", split(0, 20000)), oneHour: 20000},
			{name: "stream, split grows", stream: true, body: stream(split(0, 100), split(0, 20000)), oneHour: 20000},
			{name: "stream, empty split at the end", stream: true, body: stream(split(0, 20000), split(0, 0)), oneHour: 20000},
			{name: "stream, malformed split at the start", stream: true, body: stream(`,"cache_creation":0`, "")},
		} {
			t.Run(m.model+"/"+tc.name, func(t *testing.T) {
				t.Parallel()
				want := fmt.Sprintf("%.6f", (1000*m.input+50000*m.read+float64(20000-tc.oneHour)*m.fiveMinute+float64(tc.oneHour)*m.oneHour+1000*m.output)/1e6)
				if got := priceOf("anthropic", m.model, serveUsage(t, "anthropic", m.model, tc.body, tc.stream)); got != want {
					t.Errorf("cost = %s, want %s", got, want)
				}
			})
		}
	}
}

// Moonshot documents cached_tokens both in prompt_tokens_details and at the
// top level of usage. The two spellings must price the same, and the details
// win when they state a count.
func TestMoonshotTopLevelCachedTokensArePriced(t *testing.T) {
	t.Parallel()
	const model = "kimi-k3.1-pro"
	price := func(cache string) string {
		body := `{"id":"x","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10000,"completion_tokens":1000,"total_tokens":11000` + cache + `}}`
		return priceOf("moonshot", model, serveUsage(t, "moonshot", model, body, false))
	}
	logged := serveUsage(t, "moonshot", model, `{"id":"x","choices":[],"usage":{"prompt_tokens":10000,"completion_tokens":1000,"total_tokens":11000,"cached_tokens":8000}}`, false)
	if logged.ParseDetails(); logged.PromptDetails.CachedTokens != 8000 {
		t.Errorf("the request log reads %d cached tokens, want 8000", logged.PromptDetails.CachedTokens)
	}
	inDetails, uncached := price(`,"prompt_tokens_details":{"cached_tokens":8000}`), price("")
	if inDetails == uncached {
		t.Fatalf("the model has no cache-read rate to test with: both cost %s", uncached)
	}
	for name, cache := range map[string]string{
		"top level only":                 `,"cached_tokens":8000`,
		"details without a cached count": `,"cached_tokens":8000,"prompt_tokens_details":{"audio_tokens":0}`,
	} {
		if got := price(cache); got != inDetails {
			t.Errorf("%s: cost = %s, want %s", name, got, inDetails)
		}
	}
	if got := price(`,"cached_tokens":8000,"prompt_tokens_details":{"cached_tokens":0}`); got != uncached {
		t.Errorf("details state 0: cost = %s, want %s", got, uncached)
	}
}

func serveUsage(t *testing.T, provider, model, body string, stream bool) *models.Usage {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if stream {
			w.Header().Set("Content-Type", "text/event-stream")
		}
		_, _ = io.WriteString(w, body)
	}))
	defer srv.Close()

	var p chatProvider
	var err error
	cfg := config.ProviderConfig{BaseURL: srv.URL, APIKey: "test-key"}
	if provider == "anthropic" {
		p, err = anthropic.New(provider, cfg)
	} else {
		p, err = openai.New(provider, cfg)
	}
	if err != nil {
		t.Fatal(err)
	}
	req := &models.ChatCompletionRequest{Model: model, Stream: stream, Messages: []models.Message{{Role: "user", Content: []byte(`"hi"`)}}}
	if !stream {
		resp, err := p.ChatCompletion(t.Context(), req)
		if err != nil {
			t.Fatal(err)
		}
		return resp.Usage
	}
	var usage *models.Usage
	chunks, errs := p.StreamChatCompletion(t.Context(), req)
	for chunk := range chunks {
		usage = models.MergeUsage(usage, chunk.Usage)
	}
	if err := <-errs; err != nil {
		t.Fatal(err)
	}
	return usage
}

func priceOf(provider, model string, usage *models.Usage) string {
	db := modeldb.New(modeldb.BundledModels, nil)
	rc := &models.RequestContext{
		RequestID: "r", Model: model, ResolvedModel: model, Provider: provider, Metadata: map[string]string{},
		Response: &models.ChatCompletionResponse{Model: model, Usage: usage},
	}
	cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil).ProcessResponse(context.Background(), rc)
	return rc.Metadata["cost"]
}
