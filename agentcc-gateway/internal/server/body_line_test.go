package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"net"
	"net/http"
	"net/http/httptest"
	"regexp"
	"runtime"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

var lineText = strings.Repeat("long input ", 5000)

// lineRoutes are the routes whose bodies wait for their turn.
var lineRoutes = map[string]string{
	"/v1/chat/completions": `{"model":"gpt-5.5","messages":[{"role":"user","content":"TEXT"}]}`,
	"/v1/completions":      `{"model":"gpt-3.5-turbo-instruct","prompt":"TEXT"}`,
	"/v1/embeddings":       `{"model":"text-embedding-3-small","input":"TEXT"}`,
	"/v1/responses":        `{"model":"gpt-5.5","input":"TEXT"}`,
	"/v1/messages":         `{"model":"claude-held","max_tokens":16,"messages":[{"role":"user","content":"TEXT"}]}`,
}

// oneAtATime makes the servers of a test decode one large body at once.
func oneAtATime(t *testing.T) {
	before := runtime.GOMAXPROCS(2)
	t.Cleanup(func() { runtime.GOMAXPROCS(before) })
}

// takeTheTurn takes the only place of srv until the function it returns is called.
func takeTheTurn(t *testing.T, srv *Server) (leave func()) {
	t.Helper()
	srv.bodyLine.Hold = time.Hour
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", http.NoBody)
	_, leave, ok := srv.bodyLine.Enter(httptest.NewRecorder(), r, []byte(lineText))
	if !ok {
		t.Fatal("no turn in an empty line")
	}
	t.Cleanup(leave)
	return leave
}

// While the provider works on a call, the next large body is decoded: on every
// route, streamed or not, for keys whose metadata the gateway checks first too.
func TestBodyLineIsFreeWhileTheProviderWorks(t *testing.T) {
	oneAtATime(t)
	wire := &routeR2Wire{}
	var srv *Server
	var beside atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			rr := httptest.NewRecorder() // no model: 400 once it is decoded
			srv.httpServer.Handler.ServeHTTP(rr, heldBodyRequest("/v1/chat/completions", heldBodyKey, strings.NewReader(`{"messages":["`+lineText+`"]}`)))
			beside.Store(int32(rr.Code))
		}
		wire.ServeHTTP(w, r)
	}))
	t.Cleanup(upstream.Close)
	srv = newHeldBodyServer(t, upstream.URL, nil)
	srv.bodyLine.Hold, srv.bodyLine.Wait = time.Hour, 100*time.Millisecond
	for path, body := range lineRoutes {
		for _, key := range []string{heldBodyKey, heldBodyLoggedKey, heldBodyRejectKey} {
			for _, stream := range []bool{false, true} {
				if stream && path == "/v1/embeddings" {
					continue
				}
				body := strings.Replace(body, "TEXT", lineText, 1)
				if stream {
					body = strings.Replace(body, "{", `{"stream":true,`, 1)
					body = strings.Replace(body, "gpt-3.5-turbo-instruct", "gpt-5.5", 1) // the other does not stream
				}
				beside.Store(0)
				req := heldBodyRequest(path, key, strings.NewReader(body))
				req.Header.Set("x-agentcc-metadata", `{"application":"a"}`)
				rr := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(rr, req)
				if got := beside.Load(); got != http.StatusBadRequest {
					t.Errorf("%s with %s, stream %v: a large body during the provider call = %d, want 400 for its missing model (the call: %d %.200s)", path, key, stream, got, rr.Code, rr.Body)
				}
			}
		}
	}
}

// The turn lasts until the handler has decoded the body, also when a check in
// front of it ran a part of the pipeline. A call that ends before the pipeline
// gives it back too.
func TestBodyLineTurnLastsUntilTheBodyIsDecoded(t *testing.T) {
	oneAtATime(t)
	srv := newHeldBodyServer(t, "http://127.0.0.1:1", nil)
	srv.bodyLine.Wait = 100 * time.Millisecond
	for path, body := range lineRoutes {
		for _, key := range []string{heldBodyKey, heldBodyLoggedKey, heldBodyRejectKey} {
			for name, tc := range map[string]struct {
				body  string
				early bool // the pipeline lets the next one in
			}{
				"whole":  {strings.Replace(body, "TEXT", "a", 1), true},
				"broken": {strings.Replace(body, "TEXT", "a", 1) + "}", false},
			} {
				early := false
				req := heldBodyRequest(path, key, strings.NewReader(tc.body))
				req.Header.Set("x-agentcc-metadata", `{"application":"a"}`)
				rr := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(rr, req.WithContext(models.WithBodyLine(req.Context(), func() { early = true })))
				if early != tc.early {
					t.Errorf("%s with %s, %s body: the pipeline let the next one in = %v, want %v (%d %.200s)", path, key, name, early, tc.early, rr.Code, rr.Body)
				}
			}
			for range 2 {
				rr := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(rr, heldBodyRequest(path, key, strings.NewReader(`{"`+lineText)))
				if rr.Code != http.StatusBadRequest {
					t.Errorf("%s with %s: a large broken body = %d %.200s, want 400 each time", path, key, rr.Code, rr.Body)
				}
			}
		}
	}
}

// Large bodies wait, whatever content type they name. A body that is small, too
// large or without a valid key has its answer at once and takes nobody's turn.
func TestBodyLineWhoWaits(t *testing.T) {
	oneAtATime(t)
	send := func(srv *Server, path, key, contentType, timeout, body string) *httptest.ResponseRecorder {
		req := heldBodyRequest(path, key, strings.NewReader(body))
		req.Header.Set("Content-Type", contentType)
		req.Header.Set("x-agentcc-timeout", timeout)
		rr := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rr, req)
		return rr
	}
	large := `{"messages":["` + lineText + `"]}`
	srv := newHeldBodyServer(t, "http://127.0.0.1:1", nil)
	srv.bodyLine.Wait = 50 * time.Millisecond
	takeTheTurn(t, srv)
	var all sync.WaitGroup
	paths := append(slices.Collect(maps.Keys(lineRoutes)), "/v1/batches", "/v1beta/models/gemini-held:generateContent", "/v1/models/gemini-held:streamGenerateContent",
		"/v1/count_tokens", "/v1/messages/count_tokens", "/v1/rerank", "/v1/search", "/v1beta/models/gemini-held:countTokens", "/v1beta/models/gemini-held:embedContent",
		"/v1/threads", "/v1/vector_stores/v/search")
	for _, path := range paths {
		for _, contentType := range []string{"application/json", "text/plain", ""} {
			all.Go(func() {
				rr := send(srv, path, heldBodyKey, contentType, "4s", large) // it waits for half of that
				if rr.Code != http.StatusServiceUnavailable || rr.Header().Get("Retry-After") != "1" || !strings.Contains(rr.Body.String(), "large requests waiting") {
					t.Errorf("%s, content type %q = %d %.200s, want 503 with Retry-After after the wait", path, contentType, rr.Code, rr.Body)
				}
			})
		}
	}
	all.Wait()

	srv = newHeldBodyServer(t, "http://127.0.0.1:1", func(cfg *config.Config) {
		cfg.Server.MaxRequestBodySize = 100 << 10
		cfg.Server.MaxWaitingBodies = 1
	})
	srv.bodyLine.Wait = time.Minute
	leave := takeTheTurn(t, srv)
	for name, tc := range map[string]struct {
		key, body string
		want      int
	}{
		"small":            {heldBodyKey, `{"messages":[]}`, http.StatusBadRequest},
		"too large":        {heldBodyKey, large + large, http.StatusRequestEntityTooLarge},
		"unknown key":      {"sk-unknown", large, http.StatusUnauthorized},
		"no key":           {"", large, http.StatusUnauthorized},
		"unknown, too big": {"sk-unknown", large + large, http.StatusUnauthorized},
	} {
		if rr := send(srv, "/v1/chat/completions", tc.key, "application/json", "1m", tc.body); rr.Code != tc.want {
			t.Errorf("%s = %d %.200s, want %d", name, rr.Code, rr.Body, tc.want)
		}
	}
	var waiting sync.WaitGroup
	waiting.Go(func() {
		if rr := send(srv, "/v1/chat/completions", heldBodyKey, "application/json", "1m", large); rr.Code != http.StatusBadRequest {
			t.Errorf("a body whose turn came = %d %.200s, want 400 for its missing model", rr.Code, rr.Body)
		}
	})
	time.Sleep(20 * time.Millisecond)
	leave()
	waiting.Wait()
}

// A body waits longer than the shortest wait when its call has time for that.
func TestBodyLineWaitsForHalfOfTheTimeOfTheCall(t *testing.T) {
	oneAtATime(t)
	srv := newHeldBodyServer(t, "http://127.0.0.1:1", func(cfg *config.Config) {
		cfg.Server.MaxRequestTimeout = 4 * time.Second
	})
	srv.bodyLine.Wait = 20 * time.Millisecond
	leave := takeTheTurn(t, srv)
	time.AfterFunc(300*time.Millisecond, leave)
	for name, tc := range map[string]struct {
		timeout string
		want    int
	}{
		"the setting":     {"", http.StatusBadRequest}, // no model
		"a short timeout": {"200ms", http.StatusServiceUnavailable},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			req := heldBodyRequest("/v1/chat/completions", heldBodyKey, strings.NewReader(`{"messages":["`+lineText+`"]}`))
			if tc.timeout != "" {
				req.Header.Set("x-agentcc-timeout", tc.timeout)
			}
			rr := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(rr, req)
			if rr.Code != tc.want {
				t.Errorf("status %d %.200s, want %d", rr.Code, rr.Body, tc.want)
			}
		})
	}
}

// A setting of 0 or less decodes every body at once.
func TestBodyLineOff(t *testing.T) {
	oneAtATime(t)
	for _, setting := range []int{0, -1} {
		srv := newHeldBodyServer(t, "http://127.0.0.1:1", func(cfg *config.Config) { cfg.Server.MaxWaitingBodies = setting })
		takeTheTurn(t, srv)
		rr := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rr, heldBodyRequest("/v1/chat/completions", heldBodyKey, strings.NewReader(`{"messages":["`+lineText+`"]}`)))
		if rr.Code != http.StatusBadRequest {
			t.Errorf("max_waiting_bodies %d: %d %.200s, want 400 for the missing model", setting, rr.Code, rr.Body)
		}
	}
}

// The room for list entries belongs to max_in_flight_body_bytes, with the line and
// without it. Without that limit, every number of entries reaches the handler.
func TestEntriesNeedRoomOnEveryRoute(t *testing.T) {
	entries := strings.Repeat(`{},`, 99_999) + `{}`
	texts := strings.Repeat(`"",`, 199_999) + `""`
	bodies := map[string]string{
		"/v1/chat/completions": `{"messages":[` + entries + `]}`,
		"/v1/completions":      `{"prompt":[` + entries + `]}`,
		"/v1/embeddings":       `{"input":[` + entries + `]}`,
		"/v1/responses":        `{"input":[` + entries + `]}`,
		"/v1/messages":         `{"messages":[` + entries + `]}`,
		"/v1/batches":          `{"requests":[{"messages":[` + entries + `]}]}`,
		"/v1beta/models/gemini-held:generateContent": `{"contents":[` + entries + `]}`,
		"/v1beta/models/gemini-held:countTokens":     `{"contents":[` + entries + `]}`,
		"/v1beta/models/gemini-held:embedContent":    `{"content":{"parts":[` + entries + `]}}`,
		"/v1/count_tokens":                           `{"messages":[` + entries + `]}`,
		"/v1/messages/count_tokens":                  `{"messages":[` + entries + `]}`,
		"/v1/rerank":                                 `{"documents":[` + texts + `]}`,
		"/v1/search":                                 `{"query":[` + texts + `]}`,
		"/v1/threads":                                `{"messages":[` + entries + `,` + entries + `]}`,
		"/v1/threads/t/runs":                         `{"additional_messages":[` + entries + `,` + entries + `]}`,
		"/v1/vector_stores/v/search":                 `{"query":[` + texts + `]}`,
	}
	for name, tc := range map[string]struct {
		limit   int64
		waiting int
		refused bool
	}{
		"with the line":     {1 << 20, 1, true},
		"without the line":  {1 << 20, 0, true},
		"without the limit": {0, 0, false},
	} {
		srv := newHeldBodyServer(t, "http://127.0.0.1:1", func(cfg *config.Config) {
			cfg.Server.MaxInFlightBodyBytes, cfg.Server.MaxWaitingBodies = tc.limit, tc.waiting
		})
		for path, body := range bodies {
			rr := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(rr, heldBodyRequest(path, heldBodyKey, strings.NewReader(body)))
			if refused := rr.Code == http.StatusRequestEntityTooLarge && strings.Contains(rr.Body.String(), "too_many_entries"); refused != tc.refused {
				t.Errorf("%s, %s = %d %.200s, want refused for its entries: %v", name, path, rr.Code, rr.Body, tc.refused)
			}
		}
	}
}

// A body that is no JSON gets the 400 of its handler on every route.
func TestABodyThatIsNoJSONGetsA400(t *testing.T) {
	srv := newHeldBodyServer(t, "http://127.0.0.1:1", func(cfg *config.Config) { cfg.Server.MaxInFlightBodyBytes = 1 << 20 })
	paths := append(slices.Collect(maps.Keys(lineRoutes)), "/v1/batches", "/v1beta/models/gemini-held:generateContent",
		"/v1/count_tokens", "/v1/messages/count_tokens", "/v1/rerank", "/v1/search", "/v1beta/models/gemini-held:countTokens", "/v1beta/models/gemini-held:embedContent")
	for _, path := range paths {
		for _, body := range []string{`:`, `"a":1`, `[1]:2`, `}:`} {
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, heldBodyRequest(path, heldBodyKey, strings.NewReader(body)))
			if w.Code != http.StatusBadRequest {
				t.Errorf("%s with %s = %d %.200s, want 400", path, body, w.Code, w.Body)
			}
		}
	}
}

// A batch item waits as long as its batch gives it: nobody sends it again.
func TestBodyLineBatchItemWaits(t *testing.T) {
	oneAtATime(t)
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !answerModelList(w, r) {
			w.Header().Set("Content-Type", "application/json")
			io.WriteString(w, `{"id":"c","object":"chat.completion","model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
		}
	}))
	defer up.Close()
	cfg := config.DefaultConfig()
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIFormat: "openai", Models: []string{"gpt-4o"}}
	srv := chargeEvidenceGateway(t, cfg)
	srv.bodyLine.Wait = 20 * time.Millisecond
	leave := takeTheTurn(t, srv)
	p := srv.newBatchProcessor(nil)
	defer p.Stop()
	item := &models.ChatCompletionRequest{Model: "gpt-4o", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"` + lineText + `"`)}}}
	b := p.Submit([]*models.ChatCompletionRequest{item, item, item}, 3)
	time.Sleep(200 * time.Millisecond)
	if b.GetCompletedAt() != nil {
		t.Fatalf("the items ended before their turn: %+v", b.Results[0])
	}
	leave()
	for end := time.Now().Add(10 * time.Second); b.GetCompletedAt() == nil && time.Now().Before(end); {
		time.Sleep(time.Millisecond)
	}
	if b.GetCompletedAt() == nil {
		t.Fatal("the batch did not end")
	}
	for i, result := range b.Results {
		if result.Status != "success" {
			t.Errorf("item %d = %+v, want an answer", i, result)
		}
	}
}

// lineBehindABudget is a server where one body has its turn and each request body
// needs room in a budget of limit bytes. ended gets each status.
func lineBehindABudget(t *testing.T, limit int64, waiting int) (server *httptest.Server, line *middleware.BodyLine, leave func(), ended chan int) {
	line = middleware.NewBodyLine(1, 1, waiting, 0)
	line.Hold, line.Wait = time.Hour, time.Minute
	_, leave, _ = line.Enter(nil, httptest.NewRequest(http.MethodPost, "/", http.NoBody), []byte(lineText))
	t.Cleanup(leave)
	ended = make(chan int, 16)
	handler := waitToDecode(line, 0, checksOfCaller(nil))(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	handler = middleware.MaxInFlightBodyBytes(limit, 0, 0, 0, 0)(handler)
	server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rr := httptest.NewRecorder()
		handler.ServeHTTP(rr, r)
		ended <- rr.Code
		w.WriteHeader(rr.Code)
	}))
	t.Cleanup(server.Close)
	return server, line, leave, ended
}

// A caller that hangs up leaves the line at once, and its bytes are free again.
func TestBodyLineCallerThatHangsUp(t *testing.T) {
	server, _, leave, ended := lineBehindABudget(t, int64(len(lineText)), 8)
	post := func(ctx context.Context) {
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, server.URL+"/v1/chat/completions", strings.NewReader(lineText))
		if err != nil {
			t.Error(err)
			return
		}
		if resp, err := server.Client().Do(req); err == nil {
			resp.Body.Close()
		}
	}
	ctx, hangUp := context.WithCancel(t.Context())
	var calls sync.WaitGroup
	calls.Go(func() { post(ctx) })
	select {
	case code := <-ended:
		t.Fatalf("the call ended with %d before its turn", code)
	case <-time.After(200 * time.Millisecond):
	}
	hangUp()
	select {
	case code := <-ended:
		if code == http.StatusOK {
			t.Error("the call that hung up had its turn")
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the call that hung up still waits")
	}
	calls.Go(func() { post(t.Context()) }) // needs all the room
	time.Sleep(50 * time.Millisecond)
	leave()
	calls.Wait()
	if code := <-ended; code != http.StatusOK {
		t.Errorf("the next call = %d, want 200", code)
	}
}

// A gateway that stops serves the bodies that wait.
func TestBodyLineShutdown(t *testing.T) {
	oneAtATime(t)
	srv := newHeldBodyServer(t, "http://127.0.0.1:1", nil)
	srv.bodyLine.Wait = time.Minute
	leave := takeTheTurn(t, srv)
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() { _ = srv.httpServer.Serve(ln) }()
	answer := make(chan int, 1)
	go func() {
		req := heldBodyRequest("/v1/chat/completions", heldBodyKey, strings.NewReader(`{"messages":["`+lineText+`"]}`))
		req.RequestURI, req.URL.Scheme, req.URL.Host = "", "http", ln.Addr().String()
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Errorf("the call that waited: %v", err)
			answer <- 0
			return
		}
		resp.Body.Close()
		answer <- resp.StatusCode
	}()
	for came := false; !came; time.Sleep(time.Millisecond) {
		srv.inFlightMu.Lock()
		came = srv.inFlight == 1
		srv.inFlightMu.Unlock()
		if t.Context().Err() != nil {
			t.Fatal("the call never came")
		}
	}
	stopped := make(chan error, 1)
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		stopped <- srv.Shutdown(ctx)
	}()
	select {
	case code := <-answer:
		t.Fatalf("the stop ended the call with %d", code)
	case <-time.After(100 * time.Millisecond):
	}
	leave()
	if code := <-answer; code != http.StatusBadRequest {
		t.Errorf("the call that waited = %d, want 400 for its missing model", code)
	}
	if err := <-stopped; err != nil {
		t.Errorf("shutdown: %v", err)
	}
}

type brokenBody struct{ sent bool }

func (b *brokenBody) Read(p []byte) (int, error) {
	if b.sent {
		return 0, io.ErrUnexpectedEOF
	}
	b.sent = true
	return copy(p, `{"model":"gpt-5.5"}`), nil
}

// A batch has a limit of its own, whatever max_request_body_size is. What is larger, or
// has too many list entries, is refused before it is decoded.
func TestABatchIsReadUpToItsOwnLimit(t *testing.T) {
	padded := func(batch string, size int) string { return batch + strings.Repeat(" ", size-len(batch)) }
	entries := `{"requests":[{"model":"m","messages":[` + strings.Repeat(`{},`, 3_000_000) + `{}]}]}`
	for _, maxBody := range []int64{1 << 20, 50 << 20} {
		srv := newHeldBodyServer(t, "http://127.0.0.1:1", func(cfg *config.Config) {
			cfg.Server.MaxRequestBodySize, cfg.Server.MaxInFlightBodyBytes = maxBody, 75<<20
		})
		for name, tc := range map[string]struct {
			body string
			code int
			says string
		}{
			"larger than max_request_body_size": {roomBatch(2 << 20), http.StatusAccepted, `"batch_id"`},
			"at its limit":                      {padded(roomBatch(10), maxBatchBodySize), http.StatusAccepted, `"batch_id"`},
			"over its limit":                    {padded(roomBatch(10), maxBatchBodySize+1), http.StatusRequestEntityTooLarge, "request_too_large"},
			"entries at the limit":              {padded(entries, maxBatchBodySize), http.StatusRequestEntityTooLarge, "too_many_entries"},
			"entries over the limit":            {padded(entries, maxBatchBodySize+1), http.StatusRequestEntityTooLarge, "request_too_large"},
		} {
			r, w := heldBodyRequest("/v1/batches", heldBodyKey, strings.NewReader(tc.body)), httptest.NewRecorder()
			var before, after runtime.MemStats
			runtime.ReadMemStats(&before)
			srv.httpServer.Handler.ServeHTTP(w, r)
			runtime.ReadMemStats(&after)
			if w.Code != tc.code || !strings.Contains(w.Body.String(), tc.says) {
				t.Errorf("%s, max_request_body_size %d = %d %.200s, want %d %s", name, maxBody, w.Code, w.Body, tc.code, tc.says)
			}
			// Decoded, the entries take more than 600 MiB. To read the body takes some copies of it.
			if used := (after.TotalAlloc - before.TotalAlloc) >> 20; used > 150 {
				t.Errorf("%s, max_request_body_size %d: used %d MiB, so it was decoded", name, maxBody, used)
			}
		}
	}
}

// The room for list entries follows what the guardrails of the caller's organization do.
func TestChecksOfTheCallersOrganization(t *testing.T) {
	tenants := tenant.NewStore()
	for org, action := range map[string]string{"org-reads": "block", "org-rewrites": "redact"} {
		tenants.Set(org, &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{Checks: map[string]*tenant.GuardrailCheck{"pii-detection": {Enabled: true, Action: action}}}})
	}
	registry := map[string]guardrails.Guardrail{"pii-detection": pii.New(nil)}
	engine := pipeline.NewEngine(guardrails.NewPlugin(guardrails.NewEngine(config.GuardrailsConfig{Enabled: true}, registry), registry, nil, policy.NewStore(), tenants))
	for org, want := range map[string]middleware.CallerChecks{"org-none": middleware.NoChecks, "org-reads": middleware.ReadingChecks, "org-rewrites": middleware.RewritingChecks} {
		if got := checksOfKey(t.Context(), engine, auth.Identity{OrgID: org, KeyID: "key-1"}); got != want {
			t.Errorf("the checks of %s = %d, want %d", org, got, want)
		}
	}
}

// What is refused without the line is refused with it, in the same words and
// without a wait: a body that could not be read, and a bad metadata header.
func TestBodyLineRefusalsStay(t *testing.T) {
	oneAtATime(t)
	off := newHeldBodyServer(t, "http://127.0.0.1:1", func(cfg *config.Config) { cfg.Server.MaxWaitingBodies = 0 })
	on := newHeldBodyServer(t, "http://127.0.0.1:1", nil)
	on.bodyLine.Wait = 50 * time.Millisecond
	takeTheTurn(t, on)
	requestID := regexp.MustCompile(`"request_id":"[^"]*"`)
	send := func(srv *Server, path, contentType, metadata string, body io.Reader) string {
		req := heldBodyRequest(path, heldBodyKey, body)
		req.Header.Set("Content-Type", contentType)
		if metadata != "" {
			req.Header.Set("x-agentcc-metadata", metadata)
		}
		rr := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rr, req)
		return fmt.Sprintln(rr.Code, requestID.ReplaceAllString(rr.Body.String(), ""))
	}
	names := make(map[string]string, MaxCallerMetadataKeys+1)
	for i := range MaxCallerMetadataKeys + 1 {
		names[fmt.Sprintf("k%d", i)] = "v"
	}
	raw, _ := json.Marshal(names)
	tooMany := string(raw)
	for path := range lineRoutes {
		for _, contentType := range []string{"application/json", "text/plain", ""} {
			want, got := send(off, path, contentType, "", &brokenBody{}), send(on, path, contentType, "", &brokenBody{})
			if got != want || !strings.HasPrefix(want, "400") {
				t.Errorf("%s, content type %q, unread body = %s, want %s", path, contentType, got, want)
			}
		}
		want, got := send(off, path, "application/json", tooMany, strings.NewReader(lineText)), send(on, path, "application/json", tooMany, strings.NewReader(lineText))
		if got != want || !strings.HasPrefix(want, "400") || !strings.Contains(want, "metadata") {
			t.Errorf("%s, bad metadata header = %s, want %s", path, got, want)
		}
	}
}
