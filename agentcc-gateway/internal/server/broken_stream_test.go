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

// A stream whose connection breaks, or that the provider marks as failed, reaches the
// client as an error, whichever API it speaks, and never with the end of a complete
// answer. What it used is recorded all the same: as the provider told it, else as an
// estimate from the text.
func TestAStreamThatBrokeDoesNotEndAsComplete(t *testing.T) {
	const cohereBegin = `data: {"type":"message-start","id":"m"}` + "\n\n" + `data: {"type":"content-delta","delta":{"message":{"content":{"text":"half an"}}}}` + "\n\n"
	claude := []string{`{"type":"message_start","message":{"id":"m","model":"some-model","usage":{"input_tokens":1000,"output_tokens":1}}}`,
		`{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}`,
		`{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"half an"}}`}
	claudeCall := append(claude[:3:3], `{"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"t","name":"run","input":{}}}`,
		`{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\"path\":"}}`)
	sse := "data: " + strings.Join(claude, "\n\ndata: ") + "\n\n"
	frames := func(event string, payloads ...string) string {
		w := httptest.NewRecorder()
		for _, payload := range payloads {
			presenceAWSFrame(w, event, payload)
		}
		return w.Body.String()
	}
	converse := frames("messageStart", `{"role":"assistant"}`) + frames("contentBlockDelta", `{"contentBlockIndex":0,"delta":{"text":"half an"}}`)
	streams := map[string]struct{ format, body, cost string }{
		"anthropic, cut off":                          {"anthropic", sse, ""},
		"anthropic, cut off in a call":                {"anthropic", "data: " + strings.Join(claudeCall, "\n\ndata: ") + "\n\n", ""},
		"bedrock, cut off":                            {"bedrock", frames("chunk", claude...), ""},
		"bedrock, cut off in a call":                  {"bedrock", frames("chunk", claudeCall...), ""},
		"bedrock, cut off in the next event":          {"bedrock", frames("chunk", claude...) + "\x00\x00\x01", ""},
		"bedrock converse, cut off":                   {"bedrock", converse, ""},
		"bedrock converse, cut off in the next event": {"bedrock", converse + "\x00\x00\x01", ""},
		"gemini, cut off":                             {"gemini", `data: {"candidates":[{"content":{"role":"model","parts":[{"text":"half an"}]}}],"usageMetadata":{"promptTokenCount":1000,"candidatesTokenCount":500,"totalTokenCount":1500}}` + "\n\n", "0.002000"},
		"cohere, cut off":                             {"cohere", cohereBegin, ""},
		"cohere, an error":                            {"cohere", cohereBegin + `data: {"type":"message-end","delta":{"finish_reason":"ERROR","error":"an internal error occurred","usage":{"billed_units":{"input_tokens":1000,"output_tokens":500},"tokens":{"input_tokens":1000,"output_tokens":500}}}}` + "\n\n", "0.002000"},
		"cohere, too slow":                            {"cohere", cohereBegin + `data: {"type":"message-end","delta":{"finish_reason":"TIMEOUT"}}` + "\n\n", ""},
	}
	for name, tc := range streams {
		t.Run(name, func(t *testing.T) {
			vendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = io.WriteString(w, tc.body)
				if strings.HasSuffix(name, "cut off") {
					w.(http.Flusher).Flush()
					panic(http.ErrAbortHandler)
				}
			}))
			defer vendor.Close()
			cfg := config.DefaultConfig()
			model := "some-model"
			if strings.Contains(name, "converse") {
				model = "us.some-model" // an inference profile is asked in this form
			}
			vendorCfg := config.ProviderConfig{BaseURL: vendor.URL, APIFormat: tc.format, APIKey: "test-key", Models: []string{model}}
			if tc.format == "bedrock" {
				vendorCfg.APIKey, vendorCfg.AWSAccessKeyID, vendorCfg.AWSSecretAccessKey, vendorCfg.AWSRegion = "", "SYNTHETIC", "synthetic", "us-east-1"
			}
			cfg.Providers["vendor"] = vendorCfg
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			db := modeldb.New(map[string]*modeldb.ModelInfo{model: {Pricing: modeldb.PricingInfo{InputPerToken: 1e-6, OutputPerToken: 2e-6}}}, nil)
			capture := &chargeCapture{}
			srv := New(cfg, "", registry, pipeline.NewEngine(cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil), capture), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
			srv.ready.Store(true)
			for _, api := range []struct{ path, body, failed, complete string }{
				{"/v1/chat/completions", `{"model":"some-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`, `"error"`, `"finish_reason":"stop"`},
				{"/v1/messages", `{"model":"some-model","stream":true,"max_tokens":60,"messages":[{"role":"user","content":"hi"}]}`, "event: error", "message_stop"},
				{"/v1beta/models/some-model:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, `"error"`, `"finishReason"`},
			} {
				api.path, api.body = strings.Replace(api.path, "some-model", model, 1), strings.Replace(api.body, "some-model", model, 1)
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
