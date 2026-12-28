package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// ownOpenAI is a gateway whose provider "openai" is at OpenAI's own address, where a
// stand-in answers: with refusals[model], else with status and body for a model that begins
// with "gpt-4", "gpt-3" or "text-" or has "codex" in it, and with an answer for any other.
type ownOpenAI struct {
	srv      *Server
	status   int
	body     string
	refusals map[string]openAIRefusal

	mu    sync.Mutex
	asked []string
}

type openAIRefusal struct {
	status int
	body   string
}

const ownOpenAIKey = "sk-agentcc-ended-fixture"

// newOwnOpenAI lists listed, or some models of each kind.
func newOwnOpenAI(t *testing.T, routing *tenant.RoutingConfig, listed ...string) *ownOpenAI {
	t.Helper()
	return newOwnOpenAIWith(t, nil, "", routing, listed...)
}

func newOwnOpenAIWith(t *testing.T, redis *redisstate.Client, prefix string, routing *tenant.RoutingConfig, listed ...string) *ownOpenAI {
	t.Helper()
	return newVendorAt(t, "openai", "openai", "http://api.openai.com", redis, prefix, routing, listed...)
}

// newVendorAt is newOwnOpenAIWith for the provider id in this form at this address.
func newVendorAt(t *testing.T, id, format, address string, redis *redisstate.Client, prefix string, routing *tenant.RoutingConfig, listed ...string) *ownOpenAI {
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
		if _, deployment, ok := strings.Cut(r.URL.Path, "/deployments/"); ok { // Azure's form
			req.Model, _, _ = strings.Cut(deployment, "/")
		}
		g.mu.Lock()
		g.asked = append(g.asked, req.Model)
		g.mu.Unlock()
		name := strings.TrimPrefix(req.Model, "openai/")
		old := strings.HasPrefix(name, "gpt-4") || strings.HasPrefix(name, "gpt-3") || strings.HasPrefix(name, "text-") || strings.Contains(name, "codex")
		refused, has := g.refusals[name]
		switch {
		case has:
			w.WriteHeader(refused.status)
			_, _ = io.WriteString(w, refused.body)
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
	cfg.Redis.Prefix = prefix
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "k", Key: ownOpenAIKey, Owner: "o", KeyType: "internal", Metadata: map[string]string{"org_id": "org-ended"}}}
	if len(listed) == 0 {
		listed = []string{"gpt-4-turbo", "gpt-6-luna", "gpt-4-0125-preview", "gpt-3.5-turbo-instruct", "text-similarity-ada-001", "gpt-5.2-codex", "gpt-4-unknown"}
	}
	cfg.Providers[id] = config.ProviderConfig{BaseURL: address, APIKey: "sk-fixture", APIFormat: format, Models: listed,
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
	engine := pipeline.NewEngine(authplugin.New(keys, true))
	if redis != nil {
		g.srv = New(cfg, "", registry, engine, keys, nil, nil, nil, testModelDBPtr(), tenants, nil, redis)
	} else {
		g.srv = New(cfg, "", registry, engine, keys, nil, nil, nil, testModelDBPtr(), tenants, nil)
	}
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
	geminiFor    = `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`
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
		{"the Gemini form", "/v1beta/models/MODEL:generateContent", "gpt-4-turbo", geminiFor, "gpt-5.6-sol"},
		{"the Gemini form, streamed", "/v1beta/models/MODEL:streamGenerateContent", "gpt-4-turbo", geminiFor, "gpt-5.6-sol"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g.status, g.body = http.StatusNotFound, goneAtOpenAI
			g.took()
			w := g.ask(http.MethodPost, strings.Replace(tc.path, "MODEL", tc.model, 1), strings.Replace(tc.body, "MODEL", tc.model, 1))
			if asked := g.took(); asked == "" || strings.Contains(asked, " ") {
				t.Fatalf("OpenAI was asked for %q, want one call; answer %d: %s", asked, w.Code, w.Body)
			}
			if w.Code != http.StatusGone || !strings.Contains(w.Body.String(), "use "+tc.replacement+" instead") {
				t.Errorf("answer %d: %s, want 410 with the replacement %s", w.Code, w.Body, tc.replacement)
			}
			code := `"code":"model_expired"`
			switch { // Anthropic's and Google's own words for it
			case tc.path == "/v1/messages":
				code = `"type":"not_found_error"`
			case strings.Contains(tc.path, "MODEL"):
				code = `"status":"NOT_FOUND"`
			}
			if !strings.Contains(w.Body.String(), code) {
				t.Errorf("no %s: %s", code, w.Body)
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

// Azure and OpenRouter refuse a model past their day themselves as well, each in words of
// its own. The call is sent, so a fallback still runs; without one the client is told the
// day and the replacement.
func TestAModelPastItsDayAtAzureAndOpenRouter(t *testing.T) {
	azure := openAIRefusal{http.StatusGone, `{"error":{"code":"ModelRetired","message":"This model is retired."}}`}
	for _, tc := range []struct {
		id, format, address, model string
		gone                       openAIRefusal
		day, replacement           string
	}{
		{"azure", "azure", "http://team.openai.azure.com", "gpt-5", azure, "2027-02-09", "gpt-6.2-sol"},
		{"azure", "azure", "http://team.openai.azure.com", "gpt-5-nano-2025-08-07", azure, "2027-02-09", "gpt-6-luna"},
		{"openrouter", "openai", "http://openrouter.ai/api", "mistralai/codestral-2508",
			openAIRefusal{http.StatusNotFound, `{"error":{"message":"No endpoints found for mistralai/codestral-2508.","code":404}}`}, "2026-12-31", "devstral-latest"},
	} {
		for _, fallback := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s, fallback %t", tc.model, fallback), func(t *testing.T) {
				routing := &tenant.RoutingConfig{FallbackEnabled: true, Failover: &tenant.FailoverConfig{Enabled: true, OnStatusCodes: []int{404, 410}}}
				if fallback {
					routing.ModelFallbacks = map[string][]string{tc.model: {"gpt-6-luna"}}
				}
				g := newVendorAt(t, tc.id, tc.format, tc.address, nil, "", routing, tc.model, "gpt-6-luna")
				day, err := time.Parse(time.DateOnly, tc.day)
				if err != nil {
					t.Fatal(err)
				}
				clock := &catalogClock{t: day.Add(-time.Hour)}
				g.srv.handlers.catalog = catalog.NewStore()
				if err := g.srv.handlers.catalog.Configure(catalog.Options{Now: clock.Now}); err != nil {
					t.Fatal(err)
				}
				ask := func() *httptest.ResponseRecorder {
					return g.ask(http.MethodPost, "/v1/chat/completions", strings.Replace(chatFor, "MODEL", tc.model, 1))
				}
				if w := ask(); w.Code != http.StatusOK || g.took() != tc.model {
					t.Errorf("before its day: %d: %s", w.Code, w.Body)
				}
				clock.t = day
				if w := ask(); w.Code != http.StatusOK || g.took() != tc.model {
					t.Errorf("still served on its day: %d: %s", w.Code, w.Body)
				}
				g.refusals = map[string]openAIRefusal{tc.model: tc.gone}
				w, status, asked := ask(), http.StatusGone, tc.model
				if fallback {
					status, asked = http.StatusOK, tc.model+" gpt-6-luna"
				}
				if took := g.took(); w.Code != status || took != asked {
					t.Errorf("gone: %d after %q, want %d after %q: %s", w.Code, took, status, asked, w.Body)
				}
				if !fallback && (!strings.Contains(w.Body.String(), `"code":"model_expired"`) || !strings.Contains(w.Body.String(), "was shut down on "+tc.day+"; use "+tc.replacement+" instead")) {
					t.Errorf("the client reads %s", w.Body)
				}
			})
		}
	}
}

// A job says what an answer says, whether the gateway keeps it in memory or in Redis.
func TestAJobForAModelThatIsGone(t *testing.T) {
	t.Run("in memory", func(t *testing.T) { jobForAModelThatIsGone(t, newOwnOpenAI(t, nil)) })
	t.Run("in Redis", func(t *testing.T) {
		addr := os.Getenv("TEST_REDIS_ADDR")
		if addr == "" {
			t.Skip("TEST_REDIS_ADDR not set")
		}
		client, prefix := batchtest.RedisNamespace(t, addr)
		jobForAModelThatIsGone(t, newOwnOpenAIWith(t, client, prefix, nil))
	})
}

func jobForAModelThatIsGone(t *testing.T, g *ownOpenAI) {
	t.Helper()
	g.status, g.body = http.StatusNotFound, goneAtOpenAI
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(strings.Replace(chatFor, "MODEL", "gpt-4-turbo", 1)))
	req.Header.Set("Authorization", "Bearer "+ownOpenAIKey)
	req.Header.Set("x-agentcc-async", "true")
	rec := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(rec, req)
	var queued struct {
		JobID string `json:"job_id"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &queued); err != nil || queued.JobID == "" {
		t.Fatalf("queueing: %d: %s", rec.Code, rec.Body)
	}
	for deadline := time.Now().Add(5 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		answer := g.ask(http.MethodGet, "/v1/async/"+queued.JobID, "").Body.String()
		if strings.Contains(answer, `"status":"failed"`) {
			if !strings.Contains(answer, "model_expired") || !strings.Contains(answer, "use gpt-5.6-sol instead") {
				t.Errorf("the job: %s", answer)
			}
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("the job has not failed: %s", answer)
		}
	}
}

// The client is told about the model of the attempt whose error it gets: the first one's.
func TestTheEndedModelIsTheOneThatFailed(t *testing.T) {
	unknown := openAIRefusal{http.StatusNotFound, `{"error":{"message":"The model ` + "`gpt-6-luna`" + ` does not exist or you do not have access to it.","type":"invalid_request_error","param":null,"code":"model_not_found"}}`}
	down := openAIRefusal{http.StatusInternalServerError, `{"error":{"message":"The server had an error","type":"server_error","param":null,"code":null}}`}
	gone := openAIRefusal{http.StatusNotFound, goneAtOpenAI}
	for _, tc := range []struct {
		name, asked, next string
		refusals          map[string]openAIRefusal
		status            int
		says, saysNot     string
	}{
		{"a model that is not there, then an ended one", "gpt-6-luna", "gpt-4-turbo", map[string]openAIRefusal{"gpt-6-luna": unknown, "gpt-4-turbo": gone}, http.StatusNotFound, "gpt-6-luna", "shut down"},
		{"the same, and the ended one is down", "gpt-6-luna", "gpt-4-turbo", map[string]openAIRefusal{"gpt-6-luna": unknown, "gpt-4-turbo": down}, http.StatusNotFound, "gpt-6-luna", "shut down"},
		{"an ended model, then one that is down", "gpt-4-turbo", "gpt-6-luna", map[string]openAIRefusal{"gpt-6-luna": down, "gpt-4-turbo": gone}, http.StatusGone, "model gpt-4-turbo was shut down", "gpt-6-luna"},
	} {
		g := newOwnOpenAI(t, &tenant.RoutingConfig{
			FallbackEnabled: true, Failover: &tenant.FailoverConfig{Enabled: true},
			ModelFallbacks: map[string][]string{tc.asked: {tc.next}},
		})
		g.refusals = tc.refusals
		chat := strings.Replace(chatFor, "MODEL", tc.asked, 1)
		for form, ask := range map[string][2]string{
			"chat":               {"/v1/chat/completions", chat},
			"chat, streamed":     {"/v1/chat/completions", strings.Replace(chat, "{", `{"stream":true,`, 1)},
			"messages":           {"/v1/messages", strings.Replace(chat, "{", `{"max_tokens":50,`, 1)},
			"messages, streamed": {"/v1/messages", strings.Replace(chat, "{", `{"max_tokens":50,"stream":true,`, 1)},
		} {
			t.Run(tc.name+", "+form, func(t *testing.T) {
				g.took()
				w := g.ask(http.MethodPost, ask[0], ask[1])
				if asked := g.took(); asked != tc.asked+" "+tc.next {
					t.Fatalf("OpenAI was asked for %q; answer %d: %s", asked, w.Code, w.Body)
				}
				if w.Code != tc.status || !strings.Contains(w.Body.String(), tc.says) || strings.Contains(w.Body.String(), tc.saysNot) {
					t.Errorf("answer %d: %s, want %d with %q and without %q", w.Code, w.Body, tc.status, tc.says, tc.saysNot)
				}
			})
		}
	}
}

var openAIDown = openAIRefusal{http.StatusInternalServerError, `{"error":{"message":"The server had an error","type":"server_error"}}`}

func autoAmong(t *testing.T, listed string) *ownOpenAI {
	t.Helper()
	return newOwnOpenAI(t, &tenant.RoutingConfig{
		FallbackEnabled: true, Failover: &tenant.FailoverConfig{Enabled: true},
	}, strings.Fields(listed)...)
}

// A fallback takes over from a model that is gone as from any that is not there. Auto
// plans as if there were no days: OpenAI says whether a model is gone.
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

	gone := openAIRefusal{http.StatusNotFound, goneAtOpenAI}
	for _, tc := range []struct {
		name, listed string
		refusals     map[string]openAIRefusal
		asked        string
	}{
		{"it is still served, and suits best", "gpt-4.1-nano gpt-6-luna", nil, "gpt-4.1-nano"},
		{"another one suits better", "gpt-4-turbo gpt-6-luna", nil, "gpt-6-luna"},
		{"it is gone", "gpt-4.1-nano gpt-6-luna", map[string]openAIRefusal{"gpt-4.1-nano": gone}, "gpt-4.1-nano gpt-6-luna"},
		{"the other one is down", "gpt-4-turbo gpt-6-luna", map[string]openAIRefusal{"gpt-6-luna": openAIDown}, "gpt-6-luna gpt-4-turbo"},
		{"the other one is for embeddings", "gpt-4-turbo text-embedding-3-small", nil, "gpt-4-turbo"},
		{"the other one is fine-tuned, without a price", "gpt-4-turbo ft:gpt-6-luna:acme::A1", nil, "gpt-4-turbo"},
		{"the other one is of the Realtime API", "gpt-4-turbo gpt-realtime-2.1", nil, "gpt-4-turbo"},
		// The three of the plan are gone; a live one comes after them.
		{"the whole plan is gone", "gpt-4.1-nano gpt-4.1-nano-2025-04-14 gpt-3.5-turbo gpt-5.6-sol",
			map[string]openAIRefusal{"gpt-4.1-nano": gone, "gpt-4.1-nano-2025-04-14": gone, "gpt-3.5-turbo": gone},
			"gpt-4.1-nano gpt-4.1-nano-2025-04-14 gpt-3.5-turbo gpt-5.6-sol"},
	} {
		for form, body := range map[string]string{"": chat("auto"), ", streamed": strings.Replace(chat("auto"), "{", `{"stream":true,`, 1)} {
			t.Run("auto, "+tc.name+form, func(t *testing.T) {
				g := autoAmong(t, tc.listed)
				g.refusals = tc.refusals
				if w := g.ask(http.MethodPost, "/v1/chat/completions", body); w.Code != http.StatusOK {
					t.Errorf("%d: %s", w.Code, w.Body)
				}
				if asked := g.took(); asked != tc.asked {
					t.Errorf("OpenAI was asked for %q, want %q", asked, tc.asked)
				}
			})
		}
	}
}

// The ways in which a provider says that a model is gone.
var goneAnswers = map[string]openAIRefusal{
	"404":                {http.StatusNotFound, goneAtOpenAI},
	"410":                {http.StatusGone, goneAtOpenAI},
	"400 without a code": {http.StatusBadRequest, `{"error":{"message":"The model ` + "`gpt-4.1-nano`" + ` has been deprecated","type":"invalid_request_error"}}`},
	"400 with a code":    {http.StatusBadRequest, `{"error":{"message":"Use another one","type":"invalid_request_error","code":"model_deprecated"}}`},
}

// After OpenAI has said once that a model is gone, auto asks for it last for ten minutes.
// A call that names it is always sent.
func TestAutoAsksLastForAModelThatIsGone(t *testing.T) {
	for answer, gone := range goneAnswers {
		for _, form := range []struct{ path, stream string }{
			{"/v1/chat/completions", "false"}, {"/v1/chat/completions", "true"}, {"/v1/messages", "false"}, {"/v1/messages", "true"},
		} {
			t.Run(answer+", "+form.path+", stream "+form.stream, func(t *testing.T) {
				g := autoAmong(t, "gpt-4.1-nano gpt-6-luna")
				clock := &catalogClock{t: time.Now()}
				g.srv.handlers.catalog = catalog.NewStore()
				if err := g.srv.handlers.catalog.Configure(catalog.Options{Now: clock.Now}); err != nil {
					t.Fatal(err)
				}
				both := map[string]openAIRefusal{"gpt-4.1-nano": gone, "gpt-6-luna": openAIDown}
				ask := func(step, model string, refusals map[string]openAIRefusal, status int, want string) {
					t.Helper()
					g.refusals = refusals
					body := strings.Replace(chatFor, "MODEL", model, 1)
					w := g.ask(http.MethodPost, form.path, strings.Replace(body, "{", `{"max_tokens":50,"stream":`+form.stream+`,`, 1))
					if asked := g.took(); w.Code != status || asked != want {
						t.Fatalf("%s: asked %q, want %q; answer %d, want %d: %s", step, asked, want, w.Code, status, w.Body)
					}
					if status == http.StatusGone && !strings.Contains(w.Body.String(), "model gpt-4.1-nano was shut down") {
						t.Errorf("%s: %s", step, w.Body)
					}
				}
				one := map[string]openAIRefusal{"gpt-4.1-nano": gone}
				ask("the first call", "auto", one, http.StatusOK, "gpt-4.1-nano gpt-6-luna")
				ask("the next one", "auto", one, http.StatusOK, "gpt-6-luna")
				ask("by name", "gpt-4.1-nano", one, http.StatusGone, "gpt-4.1-nano")
				ask("nothing else works", "auto", both, http.StatusGone, "gpt-6-luna gpt-4.1-nano")
				ask("only the old one works", "auto", map[string]openAIRefusal{"gpt-6-luna": openAIDown}, http.StatusOK, "gpt-6-luna gpt-4.1-nano")
				ask("it was served, so it is there", "auto", nil, http.StatusOK, "gpt-4.1-nano")
				ask("gone again", "auto", one, http.StatusOK, "gpt-4.1-nano gpt-6-luna")
				clock.Advance(10*time.Minute - time.Second)
				ask("nearly ten minutes later", "auto", one, http.StatusOK, "gpt-6-luna")
				clock.Advance(2 * time.Second)
				ask("ten minutes later", "auto", one, http.StatusOK, "gpt-4.1-nano gpt-6-luna")
			})
		}
	}

	// Alone it is always asked for.
	g := autoAmong(t, "gpt-4.1-nano")
	g.status, g.body = http.StatusNotFound, goneAtOpenAI
	for range 2 {
		if w := g.ask(http.MethodPost, "/v1/chat/completions", strings.Replace(chatFor, "MODEL", "auto", 1)); w.Code != http.StatusGone || g.took() != "gpt-4.1-nano" {
			t.Errorf("the only model: %d: %s", w.Code, w.Body)
		}
	}
}

// An operator's list keeps a name that a second provider goes on serving.
func TestTheListKeepsANameOfTwoProviders(t *testing.T) {
	h := newOwnOpenAI(t, nil).srv.handlers
	h.registry.RegisterProvider("proxy", unreachableProvider{id: "proxy"}, []string{"gpt-4-turbo"})
	own, _ := h.registry.GetProvider("openai")
	h.registry.RegisterProvider("openai", own, []string{"gpt-4-turbo"}) // the name goes to the last one
	owners := map[string]string{}
	for _, m := range h.unscopedModelObjects(httptest.NewRequest(http.MethodGet, "/v1/models", nil)) {
		owners[m.ID] = m.OwnedBy
	}
	if owners["gpt-4-turbo"] != "proxy" || owners["gpt-6-luna"] != "openai" || owners["gpt-4-0125-preview"] != "" {
		t.Errorf("the list: %v", owners)
	}
}
