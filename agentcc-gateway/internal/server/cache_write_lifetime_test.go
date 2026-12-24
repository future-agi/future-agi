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
// hours. They cost 2.5 times the input price, the others 1.25 times, and so
// do all of them when it does not state that.
func TestResponsesChargesCacheWritesByLifetime(t *testing.T) {
	const model = "gpt-6-sol"
	var details string // beside the write count
	response := func() string {
		return `{"id":"resp_1","object":"response","model":"` + model + `","status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"hi"}]}],"usage":{"input_tokens":12000,"input_tokens_details":{"cached_tokens":4000,"cache_write_tokens":7000` + details + `},"output_tokens":0,"total_tokens":12000}}`
	}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		switch {
		case !strings.HasSuffix(r.URL.Path, "/responses"):
			io.WriteString(w, `{"data":[]}`)
		case strings.Contains(string(body), `"stream":true`):
			w.Header().Set("Content-Type", "text/event-stream")
			io.WriteString(w, "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":"+response()+"}\n\n")
		default:
			io.WriteString(w, response())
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
	const allShort = "0.020300" // 1,000 at $2, 4,000 read at $0.20 and 7,000 at $2.50 per million
	for _, tc := range []struct{ name, details, want string }{
		{"both lifetimes", `,"cache_write_tokens_details":{"ttl_30m_tokens":3000,"ttl_12h_tokens":4000}`, "0.030300"}, // 4,000 of them at $5
		{"none kept for 12 hours", `,"cache_write_tokens_details":{"ttl_30m_tokens":7000,"ttl_12h_tokens":0}`, allShort},
		{"not stated", ``, allShort},
		{"null", `,"cache_write_tokens_details":null`, allShort},
		{"a null count", `,"cache_write_tokens_details":{"ttl_12h_tokens":null}`, allShort},
		{"a count that is no number", `,"cache_write_tokens_details":{"ttl_12h_tokens":"4000"}`, allShort},
		{"details that are no object", `,"cache_write_tokens_details":4000`, allShort},
	} {
		details = tc.details
		for _, stream := range []string{"", `"stream":true,`} {
			capture.charge.Store("")
			w := httptest.NewRecorder()
			body := `{"model":"` + model + `",` + stream + `"input":"hi"}`
			srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", streamRoute{path: "/v1/responses", body: body}, nil))
			if got := capture.charge.Load(); w.Code != http.StatusOK || got != tc.want {
				t.Errorf("%s, stream %v: status %d, cost %v, want 200 and %s", tc.name, stream != "", w.Code, got, tc.want)
			}
		}
	}
}
