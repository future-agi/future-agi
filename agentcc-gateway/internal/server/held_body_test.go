package server

import (
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	heldBodyKey       = "sk-held-body-plain"
	heldBodyLoggedKey = "sk-held-body-log-only" // metadata enforcement also reads the body
	heldBodyRejectKey = "sk-held-body-reject"
)

func newHeldBodyServer(t *testing.T, upstream string, configure func(*config.Config)) *Server {
	t.Helper()
	off := false
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	for _, key := range []struct{ key, mode string }{{heldBodyKey, ""}, {heldBodyLoggedKey, "log_only"}, {heldBodyRejectKey, "reject"}} {
		cfg.Auth.Keys = append(cfg.Auth.Keys, config.AuthKeyConfig{Name: key.key, Key: key.key, Owner: "synthetic", KeyType: "internal",
			MetadataEnforcement: key.mode, Metadata: map[string]string{"org_id": "org-held"}})
	}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: upstream, APIKey: "synthetic", APIFormat: "openai", AutoDiscover: &off,
		Models: []string{"gpt-5.5", "gpt-3.5-turbo-instruct", "text-embedding-3-small"}}
	cfg.Providers["anthropic"] = config.ProviderConfig{BaseURL: upstream, APIKey: "synthetic", APIFormat: "anthropic", AutoDiscover: &off,
		Models: []string{"claude-held"}}
	if configure != nil {
		configure(cfg)
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	orgs := tenant.NewStore()
	orgs.Set("org-held", &tenant.OrgConfig{MetadataSchema: &tenant.MetadataSchema{Properties: []tenant.MetadataPropertySchema{
		{Name: "application", PropertyType: "string", Required: true}}}})
	srv := New(cfg, "", registry, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, nil, testModelDBPtr(), orgs, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv
}

func heldBodyRequest(path, key string, body io.Reader) *http.Request {
	r := httptest.NewRequest(http.MethodPost, path, body)
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Authorization", "Bearer "+key)
	return r
}

// rawBodyCopies counts, from the memory profile, the copies of a body of size
// bytes that the gateway read: how many were ever made by a handler, and how many
// are alive now. A profile samples every allocation this large.
func rawBodyCopies(size int) (byHandler, alive int64) {
	for range 3 {
		runtime.GC()
	}
	records := make([]runtime.MemProfileRecord, 1024)
	for {
		n, ok := runtime.MemProfile(records, true)
		if ok {
			records = records[:n]
			break
		}
		records = make([]runtime.MemProfileRecord, n+1024)
	}
	for _, record := range records {
		if record.AllocObjects == 0 || record.AllocBytes/record.AllocObjects < int64(size) {
			continue
		}
		read, reader := false, ""
		frames := runtime.CallersFrames(record.Stack())
		for more := true; more && reader == ""; {
			var frame runtime.Frame
			frame, more = frames.Next()
			switch {
			case frame.Function == "io.ReadAll":
				read = true
			case read && (strings.Contains(frame.Function, "server.(*Handlers).") || strings.Contains(frame.Function, "enforceCallerMetadata") ||
				strings.HasSuffix(frame.Function, ".readRequestModel")):
				reader = frame.Function
			}
		}
		if reader == "" {
			continue
		}
		alive += record.InUseObjects()
		if strings.Contains(reader, "(*Handlers)") {
			byHandler += record.AllocObjects
		}
	}
	return byHandler, alive
}

// While the provider works, no byte of the body as it came is alive: no part of the
// decoded request may point into it, and no reader in front may keep it.
func TestRawBodyIsFreeWhileTheProviderWorks(t *testing.T) {
	const size = 8 << 20
	arrived, release := make(chan struct{}, 1), make(chan struct{})
	check := func(t *testing.T, srv *Server, r *http.Request) {
		t.Helper()
		madeBefore, aliveBefore := rawBodyCopies(size)
		answered := make(chan *httptest.ResponseRecorder, 1)
		go func() {
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, r)
			answered <- w
		}()
		select {
		case <-arrived:
		case w := <-answered:
			t.Fatalf("answered before the provider: %d %.300s", w.Code, w.Body)
		case <-time.After(time.Minute):
			t.Fatal("the provider got no call")
		}
		made, alive := rawBodyCopies(size)
		release <- struct{}{}
		<-answered
		if made -= madeBefore; made != 0 {
			t.Errorf("the handler made %d copies of the body, want the one read in front of it", made)
		}
		if alive -= aliveBefore; alive > 0 { // less than 0: an earlier test's body was freed late
			t.Errorf("%d raw copies of the body are alive while the provider works, want 0", alive)
		}
	}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			_, _ = io.Copy(io.Discard, r.Body)
			arrived <- struct{}{}
			<-release
		}
		w.WriteHeader(http.StatusTeapot)
	}))
	t.Cleanup(upstream.Close)
	srv := newHeldBodyServer(t, upstream.URL, nil)

	chat := func(rest string) string { return `{"model":"gpt-5.5",` + rest + `}` }
	user := `"messages":[{"role":"user","content":"FILL"}]`
	for _, tc := range []struct{ name, path, key, body string }{
		{"text", "/v1/chat/completions", heldBodyKey, chat(user)},
		{"stream", "/v1/chat/completions", heldBodyKey, chat(`"stream":true,` + user)},
		{"image", "/v1/chat/completions", heldBodyKey, chat(`"messages":[{"role":"user","content":[{"type":"text","text":"look"},{"type":"image_url","image_url":{"url":"data:image/png;base64,FILL"}}]}]`)},
		{"tools", "/v1/chat/completions", heldBodyKey, chat(`"tools":[{"type":"function","function":{"name":"f","description":"FILL","parameters":{"type":"object","properties":{"a":{"type":"string"}}}}}],"tool_choice":"auto","messages":[{"role":"user","content":"hi"},{"role":"assistant","content":null,"tool_calls":[{"id":"c1","type":"function","function":{"name":"f","arguments":"{\"a\":\"b\"}"}}]},{"role":"tool","tool_call_id":"c1","content":"done"}]`)},
		{"unknown message fields", "/v1/chat/completions", heldBodyKey, chat(`"messages":[{"role":"user","name":"n","content":"hi","x_note":{"k":"v"},"x_long":"FILL"}]`)},
		{"extra fields", "/v1/chat/completions", heldBodyKey, chat(`"x_small":{"k":"v"},"x_long":"FILL","metadata":{"application":"a"},"stop":["s"],"response_format":{"type":"text"},"messages":[{"role":"user","content":"hi"}]`)},
		{"enforced metadata", "/v1/chat/completions", heldBodyLoggedKey, chat(user)},
		{"messages, native", "/v1/messages", heldBodyKey, `{"model":"claude-held","max_tokens":16,"system":"s","x_small":{"k":"v"},` + user + `}`},
		{"messages, translated", "/v1/messages", heldBodyKey, `{"model":"gpt-5.5","max_tokens":16,"system":"s",` + user + `}`},
		{"messages, enforced metadata", "/v1/messages", heldBodyLoggedKey, `{"model":"claude-held","max_tokens":16,` + user + `}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			head, tail, _ := strings.Cut(tc.body, "FILL")
			fill := io.LimitReader(repeatedByte('A'), size)
			check(t, srv, heldBodyRequest(tc.path, tc.key, io.MultiReader(strings.NewReader(head), fill, strings.NewReader(tail))))
		})
	}

	// A license call is read once more, in front of the guard.
	license, public := signLicenseToken(t, "turing_small")
	licensed := newHeldBodyServer(t, upstream.URL, func(cfg *config.Config) {
		cfg.LicenseAuth = config.LicenseAuthConfig{Enabled: true, PublicKey: public}
		openai := cfg.Providers["openai"]
		openai.Models = append(openai.Models, "turing_small")
		cfg.Providers["openai"] = openai
	})
	t.Run("license", func(t *testing.T) {
		body := `{"model":"turing_small","messages":[{"role":"user","content":"` + strings.Repeat("A", size) + `"}]}`
		check(t, licensed, heldBodyRequest("/v1/chat/completions", license, strings.NewReader(body)))
	})
}

type repeatedByte byte

func (b repeatedByte) Read(p []byte) (int, error) {
	for i := range p {
		p[i] = byte(b)
	}
	return len(p), nil
}

// A handler that knows nothing of heldBody reads every byte, then EOF as often as
// it asks, on every route whose body is read in front of its handler.
func TestHeldBodyReadsLikeAnyOther(t *testing.T) {
	tenants := tenant.NewStore()
	tenants.Set("org-held", &tenant.OrgConfig{MetadataSchema: &tenant.MetadataSchema{}})
	key := &auth.APIKey{MetadataEnforcement: "log_only", Metadata: map[string]string{"org_id": "org-held"}}
	body := " {\"model\":\"m\",\"metadata\":{\"a\":\"b\"},\"x\":\"" + strings.Repeat("\u00e9 ", 5000) + "\"}\n"
	for _, path := range []string{
		"/v1/chat/completions", "/v1/completions", "/v1/responses", "/v1/messages", "/v1/embeddings", "/v1/messages/count_tokens",
		"/v1/decisions", "/v1/systemone", "/v1/threads/runs", "/v1/images/generations", "/v1/audio/speech", "/v1/rerank", "/v1/videos",
		"/v1/scheduled", "/v1/ocr", "/v1/search",
	} {
		t.Run(path, func(t *testing.T) {
			var got []byte
			var err, again error
			var rest int
			h := enforceCallerMetadataLimits(1 << 20)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				rc := models.AcquireRequestContext()
				defer rc.Release()
				if _, refused := enforceCallerMetadata(r, RouteInspection{Pattern: path}, key, tenants, rc, 1<<20); refused != nil {
					t.Errorf("refused: %v", refused)
				}
				got, err = io.ReadAll(r.Body)
				rest, again = r.Body.Read(make([]byte, 8))
			}))
			h.ServeHTTP(httptest.NewRecorder(), heldBodyRequest(path, heldBodyKey, strings.NewReader(body)))
			if string(got) != body || err != nil {
				t.Fatalf("read %d of %d bytes, err %v", len(got), len(body), err)
			}
			if rest != 0 || again != io.EOF {
				t.Fatalf("read after the end = %d, %v, want EOF", rest, again)
			}
		})
	}
}

// The real handlers behind the readers get and send the whole body: a handler that
// forwards it sends the same bytes, one that decodes it the same input.
func TestHeldBodyReachesTheProvider(t *testing.T) {
	wire := &routeR2Wire{}
	upstream := httptest.NewServer(wire)
	t.Cleanup(upstream.Close)
	srv := newHeldBodyServer(t, upstream.URL, nil)
	text := strings.Repeat("long input ", 5000)
	for _, tc := range []struct {
		path, body string
		forwarded  bool
	}{
		{"/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"` + text + `"}]}`, false},
		{"/v1/completions", `{"model":"gpt-3.5-turbo-instruct","prompt":"` + text + `"}`, false},
		{"/v1/embeddings", `{"model":"text-embedding-3-small","input":"` + text + `"}`, false},
		{"/v1/responses", `{"model":"gpt-5.5",  "input":"` + text + `"}`, true},
		{"/v1/messages", `{"model":"claude-held",  "max_tokens":16,"messages":[{"role":"user","content":"` + text + `"}]}`, true},
		{"/v1/messages/count_tokens", `{"model":"claude-held",  "messages":[{"role":"user","content":"` + text + `"}]}`, true},
		{"/v1/threads/runs", `{"assistant_id":"asst_1",  "model":"gpt-5.5","thread":{"messages":[{"role":"user","content":"` + text + `"}]}}`, false},
	} {
		for _, key := range []string{heldBodyKey, heldBodyLoggedKey} {
			t.Run(tc.path+" "+key, func(t *testing.T) {
				_, before := wire.snapshot()
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, heldBodyRequest(tc.path, key, strings.NewReader(tc.body)))
				_, bodies := wire.snapshot()
				if len(bodies) != len(before)+1 {
					t.Fatalf("provider calls = %d, want 1: %d %.300s", len(bodies)-len(before), w.Code, w.Body)
				}
				sent := string(bodies[len(bodies)-1])
				if tc.forwarded && sent != tc.body {
					t.Errorf("the provider got %d bytes that differ from the caller's %d", len(sent), len(tc.body))
				}
				if !strings.Contains(sent, text) {
					t.Errorf("the provider did not get the whole input")
				}
			})
		}
	}
	t.Run("/v1/decisions", func(t *testing.T) {
		g := newDecisionGateway(t, decisionGatewayOptions{config: func(cfg *config.Config, _ string) {
			cfg.Auth.Keys[0].MetadataEnforcement = "log_only"
		}, orgs: map[string]*tenant.OrgConfig{"org-a": func() *tenant.OrgConfig {
			org := defaultOrgA()
			org.MetadataSchema = &tenant.MetadataSchema{}
			return org
		}()}})
		if w := g.post(t, keyByok, decisionSysBody); w.Code != http.StatusOK {
			t.Fatalf("%d %s", w.Code, w.Body)
		}
	})
}

// A read after the hand-over is the gateway's fault: 5xx and a log line on every
// dialect, never a 400 and never an empty body.
func TestReadOfATakenBodyIsAGatewayError(t *testing.T) {
	srv := newHeldBodyServer(t, "http://127.0.0.1:1", nil)
	h := srv.handlers
	before := slog.Default()
	t.Cleanup(func() { slog.SetDefault(before) })
	taken := func(path string) *http.Request {
		r := heldBodyRequest(path, heldBodyKey, strings.NewReader(`{"model":"m"}`))
		if _, err := peekBody(r, 100); err != nil {
			t.Fatal(err)
		}
		if body, err := takeBody(r, 100); err != nil || string(body) != `{"model":"m"}` {
			t.Fatalf("take = %q, %v", body, err)
		}
		return r
	}
	for path, handler := range map[string]http.HandlerFunc{
		"/v1/chat/completions": h.ChatCompletion, "/v1/messages": h.AnthropicMessages, "/v1/messages/count_tokens": h.AnthropicCountTokens,
		"/v1/completions": h.TextCompletion, "/v1/responses": h.CreateResponse, "/v1/embeddings": h.CreateEmbedding,
		"the metadata guard": enforceCallerMetadataLimits(100)(http.NotFoundHandler()).ServeHTTP,
	} {
		t.Run(path, func(t *testing.T) {
			logged := &syncBuffer{} // work of the gateway in the background logs too
			slog.SetDefault(slog.New(slog.NewTextHandler(logged, nil)))
			route := path
			if !strings.HasPrefix(route, "/") {
				route = "/v1/chat/completions"
			}
			w := httptest.NewRecorder()
			handler(w, taken(route))
			if w.Code != http.StatusInternalServerError || !strings.Contains(logged.String(), errBodyTaken.Error()) {
				t.Fatalf("answer %d %s, log %q; want a 500 and a log line", w.Code, w.Body, logged.String())
			}
		})
	}
	r := taken("/v1/chat/completions")
	if n, err := r.Body.Read(nil); n != 0 || !errors.Is(err, errBodyTaken) {
		t.Errorf("read = %d, %v", n, err)
	}
	if body, err := peekBody(r, 100); len(body) != 0 || !errors.Is(err, errBodyTaken) {
		t.Errorf("peek = %q, %v", body, err)
	}
}

type closeCounter struct {
	io.Reader
	closed int
}

func (c *closeCounter) Close() error { c.closed++; return nil }

// Whoever ends the call, a chunked body's room is given back and the body is
// closed: refused with 413 or by a policy in front of the handler, or answered.
func TestHeldBodyGivesItsRoomBack(t *testing.T) {
	wire := &routeR2Wire{}
	upstream := httptest.NewServer(wire)
	t.Cleanup(upstream.Close)
	srv := newHeldBodyServer(t, upstream.URL, func(cfg *config.Config) {
		cfg.Server.MaxRequestBodySize = 90 << 10
		cfg.Server.MaxInFlightBodyBytes, cfg.Server.MaxOrgInFlightBodyBytes = 100<<10, 100<<10
	})
	for _, path := range []string{"/v1/chat/completions", "/v1/messages"} {
		for _, tc := range []struct {
			name, key string
			size      int
			want      int
		}{
			{"answered", heldBodyKey, 80 << 10, http.StatusOK},
			{"answered, enforced metadata", heldBodyLoggedKey, 80 << 10, http.StatusOK},
			{"never read by its handler", heldBodyRejectKey, 80 << 10, http.StatusBadRequest},
			{"too large", heldBodyKey, 91 << 10, http.StatusRequestEntityTooLarge},
			{"too large, enforced metadata", heldBodyLoggedKey, 91 << 10, http.StatusRequestEntityTooLarge},
		} {
			t.Run(path+" "+tc.name, func(t *testing.T) {
				model := map[string]string{"/v1/chat/completions": "gpt-5.5", "/v1/messages": "claude-held"}[path]
				const format = `{"model":%q,"max_tokens":16,"messages":[{"role":"user","content":%q}]}`
				fill := tc.size - len(fmt.Sprintf(format, model, ""))
				for try := range 3 { // a room that is kept refuses the second call
					body := &closeCounter{Reader: strings.NewReader(fmt.Sprintf(format, model, strings.Repeat("a", fill)))}
					r := heldBodyRequest(path, tc.key, body)
					r.ContentLength = -1
					w := httptest.NewRecorder()
					srv.httpServer.Handler.ServeHTTP(w, r)
					if w.Code != tc.want || body.closed == 0 {
						t.Fatalf("call %d = %d %.200s, closed %d times; want %d and closed", try, w.Code, w.Body, body.closed, tc.want)
					}
				}
			})
		}
	}
}
