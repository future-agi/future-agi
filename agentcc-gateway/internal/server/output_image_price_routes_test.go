package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// gemini-3.1-pro-preview has a price per output image on Vertex AI. On each
// route a text answer costs its tokens, and an answer with an image, here in
// the first of a stream's two events, gets no cost. Neither changes when an
// output guardrail blocks the answer: the cost is set before the answer goes.
func TestVertexGeminiIsPricedOnEachRouteWhenItsAnswerHasNoImage(t *testing.T) {
	const model = "gemini-3.1-pro-preview"
	const text = `{"text":"a picture"}`
	const image = `{"inlineData":{"mimeType":"image/png","data":"iVBORw0KGgo="}}`
	event := func(part, rest string) string {
		return `{"candidates":[{"content":{"role":"model","parts":[` + part + `]}` + rest + `,"modelVersion":"` + model + `"}`
	}
	const end = `,"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":1000,"candidatesTokenCount":100,"totalTokenCount":1100}`
	var first string // the part an answer begins with
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.HasSuffix(r.URL.Path, ":streamGenerateContent"):
			w.Header().Set("Content-Type", "text/event-stream")
			io.WriteString(w, "data: "+event(first, `}]`)+"\n\ndata: "+event(text, end)+"\n\n")
		case strings.HasSuffix(r.URL.Path, ":generateContent"):
			w.Header().Set("Content-Type", "application/json")
			io.WriteString(w, event(first+","+text, end))
		default:
			io.WriteString(w, `{"data":[]}`)
		}
	}))
	defer upstream.Close()
	cfg := config.DefaultConfig()
	cfg.Providers["vertex_ai"] = config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "gemini", APIKey: "test-key", Models: []string{model}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	db := modeldb.New(modeldb.BundledModels, nil)
	capture := &chargeCapture{}
	serve := func(plugins ...pipeline.Plugin) *Server {
		plugins = append(plugins, cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil), capture)
		srv := New(cfg, "", registry, pipeline.NewEngine(plugins...), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
		releaseTestServer(t, srv)
		srv.ready.Store(true)
		return srv
	}
	open := serve()
	cfg.Guardrails = config.GuardrailsConfig{Enabled: true, DefaultTimeout: 2 * time.Second,
		Rules: []config.GuardrailRuleConfig{{Name: answerBlockRule, Stage: "post", Mode: "sync", Action: "block", Threshold: 0.5}}}
	checks := map[string]guardrails.Guardrail{answerBlockRule: answerBlocker{}}
	blocking := serve(guardrails.NewPlugin(guardrails.NewEngine(cfg.Guardrails, checks), checks, nil, nil, nil))

	const messages = `"messages":[{"role":"user","content":"hi"}]`
	const contents = `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`
	const file = `{"fileData":{"mimeType":"image/png","fileUri":"https://img.test/1.png"}}`
	for _, route := range []struct{ name, path, body string }{
		{"chat", "/v1/chat/completions", `{"model":"` + model + `",` + messages + `}`},
		{"chat stream", "/v1/chat/completions", `{"model":"` + model + `","stream":true,` + messages + `}`},
		{"completions", "/v1/completions", `{"model":"` + model + `","prompt":"hi"}`},
		{"completions stream", "/v1/completions", `{"model":"` + model + `","stream":true,"prompt":"hi"}`},
		{"messages", "/v1/messages", `{"model":"` + model + `","max_tokens":500,` + messages + `}`},
		{"messages stream", "/v1/messages", `{"model":"` + model + `","max_tokens":500,"stream":true,` + messages + `}`},
		{"genai", "/v1beta/models/" + model + ":generateContent", contents},
		{"genai stream", "/v1beta/models/" + model + ":streamGenerateContent?alt=sse", contents},
	} {
		for part, want := range map[string]string{text: "0.003200", image: "", file: ""} {
			first = part
			for _, srv := range []*Server{open, blocking} {
				capture.charge.Store("")
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", streamRoute{path: route.path, body: route.body}, nil))
				blocked := strings.Contains(w.Body.String(), "content_blocked")
				if got := capture.charge.Load(); got != want || blocked != (srv == blocking) || (srv == open && w.Code != http.StatusOK) {
					t.Errorf("%s, part %s, blocking %v: status %d, cost %v, want %q\n%.300s", route.name, part, srv == blocking, w.Code, got, want, w.Body.String())
				}
			}
		}
	}
}
