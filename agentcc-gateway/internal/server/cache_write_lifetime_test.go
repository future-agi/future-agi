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
	openaiprov "github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// OpenAI states how many of a Responses call's cache writes it keeps for 12
// hours. They cost 2.5 times the input price, the others 1.25 times.
func TestResponsesChargesCacheWritesByLifetime(t *testing.T) {
	const model = "gpt-6-sol"
	const response = `{"id":"resp_1","object":"response","model":"` + model + `","status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"hi"}]}],"usage":{"input_tokens":12000,"input_tokens_details":{"cached_tokens":4000,"cache_write_tokens":7000,"cache_write_tokens_details":{"ttl_30m_tokens":3000,"ttl_12h_tokens":4000}},"output_tokens":0,"total_tokens":12000}}`
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		switch {
		case !strings.HasSuffix(r.URL.Path, "/responses"):
			io.WriteString(w, `{"data":[]}`)
		case strings.Contains(string(body), `"stream":true`):
			w.Header().Set("Content-Type", "text/event-stream")
			io.WriteString(w, "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":"+response+"}\n\n")
		default:
			io.WriteString(w, response)
		}
	}))
	defer upstream.Close()
	cfg := config.DefaultConfig()
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	provider, err := openaiprov.New("openai", bridgeProviderConfig(upstream, false))
	if err != nil {
		t.Fatal(err)
	}
	registry.RegisterProvider("openai", provider, []string{model})
	db := modeldb.New(modeldb.BundledModels, nil)
	capture := &chargeCapture{}
	engine := pipeline.NewEngine(cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil), capture)
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	for _, body := range []string{`{"model":"` + model + `","input":"hi"}`, `{"model":"` + model + `","stream":true,"input":"hi"}`} {
		capture.charge.Store("")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", streamRoute{path: "/v1/responses", body: body}, nil))
		// 1,000 at $2, 4,000 read at $0.20, 3,000 at $2.50 and 4,000 at $5 per million.
		if got := capture.charge.Load(); w.Code != http.StatusOK || got != "0.030300" {
			t.Errorf("%s: status %d, cost %v, want 200 and 0.030300", body, w.Code, got)
		}
	}
}
