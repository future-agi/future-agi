package server

import (
	"fmt"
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

// cohereAnswering answers "hello" with this usage, streamed when it is asked to.
func cohereAnswering(t *testing.T, usage string) *httptest.Server {
	t.Helper()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if strings.Contains(string(body), `"stream":true`) {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, "data: {\"type\":\"message-start\",\"id\":\"c1\"}\n\ndata: {\"type\":\"content-delta\",\"delta\":{\"message\":{\"content\":{\"text\":\"hello\"}}}}\n\ndata: {\"type\":\"message-end\",\"delta\":{\"finish_reason\":\"COMPLETE\",\"usage\":%s}}\n\n", usage)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"id":"c1","finish_reason":"COMPLETE","message":{"role":"assistant","content":[{"type":"text","text":"hello"}]},"usage":%s}`, usage)
	}))
	t.Cleanup(upstream.Close)
	return upstream
}

// A chat call to Cohere counts the units that Cohere bills. It never counts more than all
// its tokens, and counts those when Cohere names no units.
func TestCohereCallsCountTheUnitsThatCohereBills(t *testing.T) {
	for name, tc := range map[string]struct {
		usage   string
		in, out int
		want    string // at $1 and $2 per million
	}{
		"fewer units than tokens":    {`{"billed_units":{"input_tokens":126,"output_tokens":84},"tokens":{"input_tokens":1589,"output_tokens":135}}`, 126, 84, "0.000294"},
		"the same":                   {`{"billed_units":{"input_tokens":1000,"output_tokens":500},"tokens":{"input_tokens":1000,"output_tokens":500}}`, 1000, 500, "0.002000"},
		"tokens only":                {`{"tokens":{"input_tokens":1000,"output_tokens":500}}`, 1000, 500, "0.002000"},
		"units only":                 {`{"billed_units":{"input_tokens":1000,"output_tokens":500}}`, 1000, 500, "0.002000"},
		"units for the input":        {`{"billed_units":{"input_tokens":100},"tokens":{"input_tokens":1000,"output_tokens":500}}`, 100, 500, "0.001100"},
		"more units than tokens":     {`{"billed_units":{"input_tokens":2000,"output_tokens":900},"tokens":{"input_tokens":1000,"output_tokens":500}}`, 1000, 500, "0.002000"},
		"units below 0 are no count": {`{"billed_units":{"input_tokens":-1,"output_tokens":-1},"tokens":{"input_tokens":1000,"output_tokens":500}}`, 1000, 500, "0.002000"},
		"nothing is billed":          {`{"billed_units":{"input_tokens":0,"output_tokens":0},"tokens":{"input_tokens":1000,"output_tokens":500}}`, 0, 0, "0.000000"},
	} {
		upstream := cohereAnswering(t, tc.usage)
		cfg := config.DefaultConfig()
		cfg.Providers["cohere"] = config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "cohere", APIKey: "test-key", Models: []string{"some-model"}}
		registry, err := providers.NewRegistry(cfg)
		if err != nil {
			t.Fatal(err)
		}
		db := modeldb.New(map[string]*modeldb.ModelInfo{"some-model": {Pricing: modeldb.PricingInfo{InputPerToken: 1e-6, OutputPerToken: 2e-6}}}, nil)
		capture := &chargeCapture{}
		srv := New(cfg, "", registry, pipeline.NewEngine(cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil), capture), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
		srv.ready.Store(true)
		for path, told := range map[string]string{
			"/v1/chat/completions": fmt.Sprintf(`"prompt_tokens":%d,"completion_tokens":%d`, tc.in, tc.out),
			"/v1/messages":         fmt.Sprintf(`"output_tokens":%d`, tc.out),
		} {
			for _, stream := range []bool{false, true} {
				capture.charge.Store("")
				w := httptest.NewRecorder()
				body := fmt.Sprintf(`{"model":"some-model","stream":%t,"max_tokens":600,"stream_options":{"include_usage":true},"messages":[{"role":"user","content":"hi"}]}`, stream)
				if strings.HasSuffix(path, "messages") {
					body = strings.Replace(body, `"stream_options":{"include_usage":true},`, "", 1)
				}
				srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", streamRoute{path: path, body: body}, nil))
				if recorded, _ := capture.charge.Load().(string); recorded != tc.want || !strings.Contains(w.Body.String(), told) {
					t.Errorf("%s, %s, stream %t: recorded %q, want %q and %s in the answer:\n%s", name, path, stream, recorded, tc.want, told, w.Body.String())
				}
			}
		}
	}
}

// On credits the units are what is charged, and nothing stays held.
func TestCohereCallsOnCreditsAreChargedByTheUnits(t *testing.T) {
	for _, path := range managedSurfaces {
		for _, stream := range []bool{false, true} {
			charged := map[string]int64{}
			for name, usage := range map[string]string{
				"units":  `{"billed_units":{"input_tokens":100,"output_tokens":40},"tokens":{"input_tokens":1500,"output_tokens":110}}`,
				"tokens": `{"tokens":{"input_tokens":100,"output_tokens":40}}`,
			} {
				a := upInt2Adapters[4]
				g := upInt2Gateway(t, a, cohereAnswering(t, usage).URL)
				w := postAs(g.srv, managedOrgKey, path, fmt.Sprintf(`{"model":%q,"stream":%t,"max_tokens":200,"messages":[{"role":"user","content":"hi"}]}`, a.model, stream))
				spent, held := settledAccount(t, g)
				if w.Code != http.StatusOK || spent == 0 || held != 0 {
					t.Errorf("%s, stream %t, %s: %d, charged %d, held %d", path, stream, name, w.Code, spent, held)
				}
				charged[name] = spent
			}
			if charged["units"] != charged["tokens"] {
				t.Errorf("%s, stream %t: charged %d by the units, want %d", path, stream, charged["units"], charged["tokens"])
			}
		}
	}
}
