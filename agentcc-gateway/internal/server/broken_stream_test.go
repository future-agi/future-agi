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

// A stream that the provider broke off reaches the client as an error, whichever API
// it speaks, and never with the end of a complete answer. What it used is recorded all
// the same: as the provider told it, else as an estimate from the text.
func TestAStreamThatBrokeDoesNotEndAsComplete(t *testing.T) {
	const cohereBegin = `data: {"type":"message-start","id":"m"}` + "\n\n" + `data: {"type":"content-delta","delta":{"message":{"content":{"text":"half an"}}}}` + "\n\n"
	streams := map[string]struct{ format, body, cost string }{
		"gemini, cut off":  {"gemini", `data: {"candidates":[{"content":{"role":"model","parts":[{"text":"half an"}]}}],"usageMetadata":{"promptTokenCount":1000,"candidatesTokenCount":500,"totalTokenCount":1500}}` + "\n\n", "0.002000"},
		"cohere, cut off":  {"cohere", cohereBegin, ""},
		"cohere, an error": {"cohere", cohereBegin + `data: {"type":"message-end","delta":{"finish_reason":"ERROR","error":"an internal error occurred","usage":{"billed_units":{"input_tokens":1000,"output_tokens":500},"tokens":{"input_tokens":1000,"output_tokens":500}}}}` + "\n\n", "0.002000"},
		"cohere, too slow": {"cohere", cohereBegin + `data: {"type":"message-end","delta":{"finish_reason":"TIMEOUT"}}` + "\n\n", ""},
	}
	for name, tc := range streams {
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
			srv.ready.Store(true)
			for _, api := range []struct{ path, body, failed, complete string }{
				{"/v1/chat/completions", `{"model":"some-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`, `"error"`, `"finish_reason":"stop"`},
				{"/v1/messages", `{"model":"some-model","stream":true,"max_tokens":60,"messages":[{"role":"user","content":"hi"}]}`, "event: error", "message_stop"},
				{"/v1beta/models/some-model:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, `"error"`, `"finishReason"`},
			} {
				if tc.format == "gemini" && strings.HasPrefix(api.path, "/v1beta") {
					continue // the vendor's own stream, passed on as it is
				}
				capture.charge.Store("")
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", streamRoute{path: api.path, body: api.body}, nil))
				got := w.Body.String()
				if !strings.Contains(got, "half an") || !strings.Contains(got, api.failed) || strings.Contains(got, api.complete) {
					t.Errorf("%s: want the half answer and an error, and no %s:\n%s", api.path, api.complete, got)
				}
				recorded, _ := capture.charge.Load().(string)
				if recorded == "" || recorded == "0.000000" || tc.cost != "" && recorded != tc.cost {
					t.Errorf("%s: recorded %q, want %q", api.path, recorded, tc.cost)
				}
			}
		})
	}
}
