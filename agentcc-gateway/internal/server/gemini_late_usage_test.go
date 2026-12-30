package server

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// A Gemini stream can tell its counts with the finish or after it. The call costs the same,
// and the client is told the same counts.
func TestGeminiStreamCostsItsCountsWhereverTheyStand(t *testing.T) {
	const counts = `"usageMetadata":{"promptTokenCount":1000,"cachedContentTokenCount":400,"candidatesTokenCount":500,"totalTokenCount":1500}`
	const finish = `{"candidates":[{"content":{"role":"model","parts":[{"text":"hi"}]},"finishReason":"STOP"}]`
	for name, stream := range map[string]string{
		"with the finish":  "data: " + finish + "," + counts + "}\n\n",
		"after the finish": "data: " + finish + "}\n\ndata: {" + counts + "}\n\n",
	} {
		google := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprint(w, stream)
		}))
		cfg := config.DefaultConfig()
		cfg.Providers["gemini"] = config.ProviderConfig{BaseURL: google.URL, APIFormat: "gemini", APIKey: "test-key", Models: []string{"gemini-house-flash"}}
		registry, err := providers.NewRegistry(cfg)
		if err != nil {
			t.Fatal(err)
		}
		db := modeldb.New(map[string]*modeldb.ModelInfo{"gemini-house-flash": {Pricing: modeldb.PricingInfo{InputPerToken: 1e-6, CachedInputPerToken: 1e-7, OutputPerToken: 2e-6}}}, nil)
		capture := &chargeCapture{}
		srv := New(cfg, "", registry, pipeline.NewEngine(cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil), capture), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
		srv.ready.Store(true)
		for _, tc := range []struct{ path, body, told string }{
			{"/v1/chat/completions", `{"model":"gemini-house-flash","stream":true,"stream_options":{"include_usage":true},"messages":[{"role":"user","content":"hi"}]}`, `"prompt_tokens":1000,"completion_tokens":500`},
			{"/v1/messages", `{"model":"gemini-house-flash","stream":true,"max_tokens":600,"messages":[{"role":"user","content":"hi"}]}`, `"usage":{"input_tokens":600,"output_tokens":500,"cache_read_input_tokens":400}`},
			{"/v1/responses", `{"model":"gemini-house-flash","stream":true,"input":"hi"}`, `"input_tokens":1000,`},
			{"/v1beta/models/gemini-house-flash:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, `"promptTokenCount":1000,"cachedContentTokenCount":400,"candidatesTokenCount":500`},
		} {
			capture.charge.Store("")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", streamRoute{path: tc.path, body: tc.body}, nil))
			// 600 in, 400 from the cache, 500 out.
			if w.Code != http.StatusOK || capture.charge.Load() != "0.001640" || !strings.Contains(w.Body.String(), tc.told) {
				t.Errorf("%s, %s: status %d, cost %v, want 0.001640 and %s in: %s", name, tc.path, w.Code, capture.charge.Load(), tc.told, w.Body)
			}
		}
		google.Close()
	}
}

// A finished Gemini stream that the provider keeps open without its counts ends as a finished
// one for every client, also when a time limit of the call is near.
func TestAFinishedGeminiStreamDoesNotEndAtTheTimeLimit(t *testing.T) {
	const limit = 900 * time.Millisecond // shorter than the wait for the counts
	const counts = `,"usageMetadata":{"promptTokenCount":1000,"cachedContentTokenCount":400,"candidatesTokenCount":500,"totalTokenCount":1500}`
	ms := fmt.Sprint(limit.Milliseconds())
	for name, tc := range map[string]struct {
		headers map[string]string
		set     func(cfg *config.Config)
	}{
		"the caller's":  {headers: map[string]string{"x-agentcc-request-timeout": ms}},
		"its deadline":  {headers: map[string]string{"x-agentcc-deadline-ms": ms}},
		"the gateway's": {set: func(cfg *config.Config) { cfg.Server.DefaultRequestTimeout = limit }},
		"the model's": {set: func(cfg *config.Config) {
			cfg.Routing.ModelTimeouts = map[string]time.Duration{"gemini-house-flash": limit}
		}},
		"the provider's": {set: func(cfg *config.Config) {
			p := cfg.Providers["gemini"]
			p.DefaultTimeout = limit
			cfg.Providers["gemini"] = p
		}},
	} {
		for _, before := range []string{"", counts} {
			for _, route := range []struct{ path, body, end string }{
				{"/v1/chat/completions", `{"model":"gemini-house-flash","stream":true,"messages":[{"role":"user","content":"hi"}]}`, "data: [DONE]"},
				{"/v1/messages", `{"model":"gemini-house-flash","stream":true,"max_tokens":600,"messages":[{"role":"user","content":"hi"}]}`, `"type":"message_stop"`},
				{"/v1/responses", `{"model":"gemini-house-flash","stream":true,"input":"hi"}`, `"type":"response.completed"`},
			} {
				t.Run(fmt.Sprintf("%s, counts before %t, %s", name, before != "", route.path), func(t *testing.T) {
					t.Parallel()
					google := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						w.Header().Set("Content-Type", "text/event-stream")
						fmt.Fprintf(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hi\"}]}}]%s}\n\n", before)
						fmt.Fprint(w, `data: {"candidates":[{"content":{"role":"model","parts":[{"text":"."}]},"finishReason":"STOP"}]}`+"\n\n")
						w.(http.Flusher).Flush()
						<-r.Context().Done()
					}))
					defer google.Close()
					cfg := config.DefaultConfig()
					cfg.Providers["gemini"] = config.ProviderConfig{BaseURL: google.URL, APIFormat: "gemini", APIKey: "test-key", Models: []string{"gemini-house-flash"}}
					if tc.set != nil {
						tc.set(cfg)
					}
					registry, err := providers.NewRegistry(cfg)
					if err != nil {
						t.Fatal(err)
					}
					db := modeldb.New(map[string]*modeldb.ModelInfo{"gemini-house-flash": {Pricing: modeldb.PricingInfo{InputPerToken: 1e-6, CachedInputPerToken: 1e-7, OutputPerToken: 2e-6}}}, nil)
					capture := &chargeCapture{}
					srv := New(cfg, "", registry, pipeline.NewEngine(cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil), capture), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
					srv.ready.Store(true)
					w := httptest.NewRecorder()
					srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", streamRoute{path: route.path, body: route.body}, tc.headers))
					if body := w.Body.String(); w.Code != http.StatusOK || capture.status.Load() != http.StatusOK || !strings.Contains(body, route.end) || strings.Contains(body, "timeout") {
						t.Errorf("status %d, recorded as %d, want a finished stream: %s", w.Code, capture.status.Load(), body)
					}
					if before != "" && capture.charge.Load() != "0.001640" {
						t.Errorf("cost %v, want 0.001640", capture.charge.Load())
					}
				})
			}
		}
	}
}
