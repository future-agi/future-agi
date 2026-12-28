package server

import (
	"encoding/json"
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

// Azure tells the usage of a stream only when it is asked for it. The same answer
// costs the same whichever API the caller speaks.
func TestAzureStreamCostsWhatAzureCounted(t *testing.T) {
	azure := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/chat/completions") {
			_, _ = io.WriteString(w, `{"data":[]}`)
			return
		}
		var req struct {
			StreamOptions struct {
				IncludeUsage bool `json:"include_usage"`
			} `json:"stream_options"`
		}
		_ = json.NewDecoder(r.Body).Decode(&req)
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, `data: {"id":"c","object":"chat.completion.chunk","model":"gpt-4o","choices":[{"index":0,"delta":{"role":"assistant","content":"hi"},"finish_reason":"stop"}]}`+"\n\n")
		if req.StreamOptions.IncludeUsage {
			_, _ = io.WriteString(w, `data: {"id":"c","object":"chat.completion.chunk","model":"gpt-4o","choices":[],"usage":{"prompt_tokens":1000,"completion_tokens":500,"total_tokens":1500}}`+"\n\n")
		}
		_, _ = io.WriteString(w, "data: [DONE]\n\n")
	}))
	defer azure.Close()
	cfg := config.DefaultConfig()
	cfg.Providers["azure"] = config.ProviderConfig{BaseURL: azure.URL, APIFormat: "azure", APIKey: "test-key", Models: []string{"gpt-4o"}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	db := modeldb.New(map[string]*modeldb.ModelInfo{"gpt-4o": {Pricing: modeldb.PricingInfo{InputPerToken: 1e-6, OutputPerToken: 2e-6}}}, nil)
	capture := &chargeCapture{}
	srv := New(cfg, "", registry, pipeline.NewEngine(cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil), capture), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	for _, tc := range []struct{ path, body string }{
		{"/v1/chat/completions", `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}`},
		{"/v1/messages", `{"model":"gpt-4o","stream":true,"max_tokens":600,"messages":[{"role":"user","content":"hi"}]}`},
		{"/v1beta/models/gpt-4o:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`},
	} {
		capture.charge.Store("")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", streamRoute{path: tc.path, body: tc.body}, nil))
		if w.Code != http.StatusOK || capture.charge.Load() != "0.002000" {
			t.Errorf("%s: status %d, cost %v, want 200 and 0.002000", tc.path, w.Code, capture.charge.Load())
		}
	}
}
