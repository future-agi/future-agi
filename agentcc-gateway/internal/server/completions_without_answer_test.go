package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// A stream on /v1/completions that ends before the model's first output is an error answer,
// as on chat, and no empty one. What the provider told about its use is recorded all the
// same. An answer that ends by itself is one, also an empty one.
func TestACompletionsStreamWithoutAnAnswerIsAnError(t *testing.T) {
	event := func(events ...string) string { return "data: " + strings.Join(events, "\n\ndata: ") + "\n\n" }
	const (
		role  = `{"id":"c","model":"some-model","choices":[{"index":0,"delta":{"role":"assistant","content":""}}]}`
		text  = `{"id":"c","model":"some-model","choices":[{"index":0,"delta":{"content":"hello"}}]}`
		more  = `{"id":"c","model":"some-model","choices":[{"index":0,"delta":{"content":" you"}}]}`
		end   = `{"id":"c","model":"some-model","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}`
		usage = `{"id":"c","model":"some-model","choices":[],"usage":{"prompt_tokens":1000,"completion_tokens":0,"total_tokens":1000}}`
		fails = `{"error":{"message":"synthetic: too many","type":"rate_limit_error","code":429}}`

		start = `{"type":"message_start","message":{"id":"m","model":"some-model","usage":{"input_tokens":1000,"output_tokens":0}}}`
		block = `{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}`
		word  = `{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}`
		stop  = `{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":0}}`
	)
	for name, tc := range map[string]struct {
		format, body string
		status       int
		says, cost   string // "" for a cost that is not looked at
	}{
		"openai, a role":                  {"openai", event(role), 502, "closed before model output", ""},
		"openai, a role and a usage":      {"openai", event(role, usage), 502, "closed before model output", "0.001000"},
		"openai, a role and [DONE]":       {"openai", event(role, "[DONE]"), 502, "closed before model output", ""},
		"openai, an error after the role": {"openai", event(role, fails), 502, "synthetic: too many", ""},
		"openai, an empty answer":         {"openai", event(role, end, usage, "[DONE]"), 200, "[DONE]", "0.001000"},
		"openai, whole":                   {"openai", event(role, role, text, more, end, usage, "[DONE]"), 200, "[DONE]", "0.001000"},
		"anthropic, a start":              {"anthropic", event(start), 502, "closed before model output", "0.001000"},
		"anthropic, an empty block":       {"anthropic", event(start, block), 502, "closed before model output", "0.001000"},
		"anthropic, an empty answer":      {"anthropic", event(start, stop, `{"type":"message_stop"}`), 200, "[DONE]", "0.001000"},
		"anthropic, whole":                {"anthropic", event(start, block, word, stop, `{"type":"message_stop"}`), 200, "hello", "0.001000"},
	} {
		t.Run(name, func(t *testing.T) {
			vendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = io.WriteString(w, tc.body)
			}))
			defer vendor.Close()
			cfg := config.DefaultConfig()
			cfg.Providers["vendor"] = config.ProviderConfig{BaseURL: vendor.URL, APIFormat: tc.format, APIKey: "test-key", Models: []string{"some-model"}}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			db := modeldb.New(map[string]*modeldb.ModelInfo{"some-model": {Pricing: modeldb.PricingInfo{InputPerToken: 1e-6, OutputPerToken: 2e-6}}}, nil)
			capture := &chargeCapture{}
			srv := New(cfg, "", registry, pipeline.NewEngine(cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil), capture), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
			defer srv.asyncWorker.Stop()
			srv.ready.Store(true)
			capture.charge.Store("")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", streamRoute{path: "/v1/completions", body: `{"model":"some-model","stream":true,"prompt":"hi"}`}, nil))
			got := w.Body.String()
			if w.Code != tc.status || !strings.Contains(got, tc.says) || tc.status != 200 && strings.Contains(got, "data:") {
				t.Errorf("HTTP %d, want %d and %q: %s", w.Code, tc.status, tc.says, got)
			}
			if name == "openai, whole" && (strings.Count(got, `"text":"hello"`) != 1 || strings.Index(got, `"text":"hello"`) > strings.Index(got, `"text":" you"`) || strings.Count(got, `"finish_reason":"stop"`) != 1 || strings.Count(got, `"text":"","finish_reason":null`) != 2) {
				t.Errorf("the answer is not whole or out of order: %s", got)
			}
			if recorded, _ := capture.charge.Load().(string); tc.cost != "" && recorded != tc.cost {
				t.Errorf("recorded %q, want %q", recorded, tc.cost)
			}
		})
	}
}
