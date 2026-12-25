package server

import (
	"context"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// ownOpenAI is a gateway whose provider "openai" is at OpenAI's own address, where a
// stand-in answers: with status and body for a model that begins with "gpt-4", "gpt-3" or
// "text-" or has "codex" in it, and with an answer for any other.
type ownOpenAI struct {
	srv    *Server
	status int
	body   string

	mu    sync.Mutex
	asked []string
}

const ownOpenAIKey = "sk-agentcc-ended-fixture"

func newOwnOpenAI(t *testing.T, routing *tenant.RoutingConfig) *ownOpenAI {
	t.Helper()
	g := &ownOpenAI{}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.Method != http.MethodPost { // Startup connectivity probe.
			_, _ = io.WriteString(w, `{"object":"list","data":[]}`)
			return
		}
		var req struct {
			Model  string `json:"model"`
			Stream bool   `json:"stream"`
		}
		_ = json.NewDecoder(r.Body).Decode(&req)
		g.mu.Lock()
		g.asked = append(g.asked, req.Model)
		g.mu.Unlock()
		name := strings.TrimPrefix(req.Model, "openai/")
		old := strings.HasPrefix(name, "gpt-4") || strings.HasPrefix(name, "gpt-3") || strings.HasPrefix(name, "text-") || strings.Contains(name, "codex")
		switch {
		case old && g.status != 0:
			w.WriteHeader(g.status)
			_, _ = io.WriteString(w, g.body)
		case req.Stream:
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, `data: {"id":"c","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{"role":"assistant","content":"served"},"finish_reason":"stop"}]}`+"\n\ndata: [DONE]\n\n")
		default:
			_, _ = io.WriteString(w, `{"id":"c","object":"chat.completion","created":1,"model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"served"},"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}}`)
		}
	}))
	t.Cleanup(upstream.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "k", Key: ownOpenAIKey, Owner: "o", KeyType: "internal", Metadata: map[string]string{"org_id": "org-ended"}}}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: "http://api.openai.com", APIKey: "sk-fixture", APIFormat: "openai",
		Models: []string{"gpt-4-turbo", "gpt-6-luna", "gpt-4-0125-preview", "gpt-3.5-turbo-instruct", "text-similarity-ada-001", "gpt-5.2-codex", "gpt-4-unknown"},
		DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, network, upstream.Listener.Addr().String())
		}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	tenants := tenant.NewStore()
	tenants.Set("org-ended", &tenant.OrgConfig{Routing: routing})
	keys := auth.NewKeyStore(cfg.Auth)
	g.srv = New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true)), keys, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, g.srv)
	g.srv.ready.Store(true)
	return g
}

func (g *ownOpenAI) ask(method, path, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(method, path, strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+ownOpenAIKey)
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(rec, req)
	return rec
}

func (g *ownOpenAI) took() string {
	g.mu.Lock()
	defer g.mu.Unlock()
	asked := strings.Join(g.asked, " ")
	g.asked = nil
	return asked
}

const (
	goneAtOpenAI = `{"error":{"message":"The model has been deprecated, learn more here: https://platform.openai.com/docs/deprecations","type":"invalid_request_error","param":null,"code":"model_not_found"}}`
	chatFor      = `{"model":"MODEL","messages":[{"role":"user","content":"hi"}]}`
)

// Past its day a model is still asked for by name. OpenAI says whether it is gone; then
// the client is told the day and the replacement, on every endpoint.
func TestAModelPastItsDayIsStillAskedFor(t *testing.T) {
	g := newOwnOpenAI(t, nil)
	for _, tc := range []struct{ name, path, model, body, replacement string }{
		{"chat", "/v1/chat/completions", "gpt-4-turbo", chatFor, "gpt-5.6-sol"},
		{"chat, streamed", "/v1/chat/completions", "gpt-4-turbo", strings.Replace(chatFor, "{", `{"stream":true,`, 1), "gpt-5.6-sol"},
		{"chat, named with its provider", "/v1/chat/completions", "openai/gpt-4-turbo", chatFor, "gpt-5.6-sol"},
		{"messages", "/v1/messages", "gpt-4-turbo", strings.Replace(chatFor, "{", `{"max_tokens":50,`, 1), "gpt-5.6-sol"},
		{"completions", "/v1/completions", "gpt-3.5-turbo-instruct", `{"model":"MODEL","prompt":"hi"}`, "gpt-5.6-terra"},
		{"embeddings", "/v1/embeddings", "text-similarity-ada-001", `{"model":"MODEL","input":"hi"}`, "text-embedding-3-small"},
		{"responses", "/v1/responses", "gpt-5.2-codex", `{"model":"MODEL","input":"hi"}`, "gpt-5.6-sol"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g.status, g.body = http.StatusNotFound, goneAtOpenAI
			g.took()
			w := g.ask(http.MethodPost, tc.path, strings.Replace(tc.body, "MODEL", tc.model, 1))
			if asked := g.took(); asked == "" || strings.Contains(asked, " ") {
				t.Fatalf("OpenAI was asked for %q, want one call; answer %d: %s", asked, w.Code, w.Body)
			}
			if w.Code != http.StatusGone || !strings.Contains(w.Body.String(), "use "+tc.replacement+" instead") {
				t.Errorf("answer %d: %s, want 410 with the replacement %s", w.Code, w.Body, tc.replacement)
			}
			if tc.path != "/v1/messages" && !strings.Contains(w.Body.String(), `"code":"model_expired"`) {
				t.Errorf("no code model_expired: %s", w.Body)
			}
		})
	}

	// OpenAI still serves it, to a customer with dedicated capacity or because it moved the
	// day; or it has something else against the request.
	g.status = 0
	if w := g.ask(http.MethodPost, "/v1/chat/completions", strings.Replace(chatFor, "MODEL", "gpt-4-turbo", 1)); w.Code != http.StatusOK {
		t.Errorf("a model that OpenAI serves after its day: %d: %s", w.Code, w.Body)
	}
	for _, other := range []struct {
		model, body string
		status      int
	}{
		{"gpt-4-turbo", `{"error":{"message":"Rate limit reached for the model","type":"requests","code":"rate_limit_exceeded"}}`, http.StatusTooManyRequests},
		{"gpt-4-turbo", `{"error":{"message":"This model's maximum context length is 128000 tokens.","type":"invalid_request_error","param":"messages","code":"context_length_exceeded"}}`, http.StatusBadRequest},
		{"gpt-4-unknown", goneAtOpenAI, http.StatusNotFound}, // no day is known for it
	} {
		g.status, g.body = other.status, other.body
		if w := g.ask(http.MethodPost, "/v1/chat/completions", strings.Replace(chatFor, "MODEL", other.model, 1)); w.Code != other.status || strings.Contains(w.Body.String(), "model_expired") {
			t.Errorf("%s with %s: %d: %s", other.model, other.body, w.Code, w.Body)
		}
	}

	// The day decides what is listed.
	list := g.ask(http.MethodGet, "/v1/models", "").Body.String()
	if strings.Contains(list, `"gpt-4-turbo"`) || !strings.Contains(list, `"gpt-6-luna"`) {
		t.Errorf("the list: %s", list)
	}
}

// A fallback takes over from a model that is gone as from any that is not there. Auto
// chooses a model past its day only when it has no other.
func TestAModelPastItsDayInRouting(t *testing.T) {
	chat := func(model string) string { return strings.Replace(chatFor, "MODEL", model, 1) }
	g := newOwnOpenAI(t, &tenant.RoutingConfig{
		FallbackEnabled: true, Failover: &tenant.FailoverConfig{Enabled: true},
		ModelFallbacks: map[string][]string{"gpt-4-turbo": {"gpt-6-luna"}},
	})
	g.status, g.body = http.StatusNotFound, goneAtOpenAI
	if w := g.ask(http.MethodPost, "/v1/chat/completions", chat("gpt-4-turbo")); w.Code != http.StatusOK || g.took() != "gpt-4-turbo gpt-6-luna" {
		t.Errorf("the fallback: %d: %s", w.Code, w.Body)
	}

	for _, tc := range []struct{ candidates, asked string }{
		{"gpt-4-turbo gpt-6-luna", "gpt-6-luna"},
		{"gpt-4-turbo", "gpt-4-turbo"},
	} {
		g := newOwnOpenAI(t, &tenant.RoutingConfig{Auto: &tenant.AutoRoutingConfig{Candidates: strings.Fields(tc.candidates)}})
		for range 3 {
			if w := g.ask(http.MethodPost, "/v1/chat/completions", chat("auto")); w.Code != http.StatusOK || g.took() != tc.asked {
				t.Errorf("auto among %s: %d: %s", tc.candidates, w.Code, w.Body)
			}
		}
	}
}
