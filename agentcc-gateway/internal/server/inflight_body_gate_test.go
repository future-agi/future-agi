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
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The body-byte gate in the whole gateway: a body over the maximum size still
// gets 413, also when it is larger than the budget; a full budget refuses the
// next large body with 503, declared or chunked, and serves a small one.
func TestInFlightBodyGate(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Server.MaxRequestBodySize = 200 << 10
	cfg.Server.MaxInFlightBodyBytes = 100 << 10
	cfg.Server.MaxOrgInFlightBodyBytes = 25 << 10
	cfg.MCP.Enabled, cfg.A2A.Enabled = true, true
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, metrics.NewRegistry(), testModelDBPtr(), tenant.NewStore(), nil)
	releaseTestServer(t, srv)
	started, release := make(chan struct{}), make(chan struct{})
	srv.router.Handle(http.MethodPost, "/v1/test/hold-body", func(w http.ResponseWriter, _ *http.Request) {
		close(started)
		<-release
		w.WriteHeader(http.StatusOK)
	})

	post := func(path string, size int, chunked bool) *httptest.ResponseRecorder {
		const head, tail = `{"messages":[{"role":"user","content":"`, `"}]}` // no model: 400 once it is read
		req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(head+strings.Repeat("a", size-len(head)-len(tail))+tail))
		req.Header.Set("Content-Type", "application/json")
		if chunked {
			req.ContentLength = -1
			req.Body = io.NopCloser(req.Body)
		}
		rr := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rr, req)
		return rr
	}
	check := func(name string, size, status int, code string) {
		for _, chunked := range []bool{false, true} {
			if rr := post("/v1/chat/completions", size, chunked); rr.Code != status || !strings.Contains(rr.Body.String(), code) {
				t.Errorf("%s, chunked %v = %d %s, want %d %s", name, chunked, rr.Code, rr.Body.String(), status, code)
			}
		}
	}

	check("a body over the maximum", 201<<10, http.StatusRequestEntityTooLarge, "request_too_large")
	check("a body larger than the budget, alone", 150<<10, http.StatusBadRequest, "missing_model")

	var held sync.WaitGroup
	held.Add(1)
	go func() {
		defer held.Done()
		if rr := post("/v1/test/hold-body", 90<<10, false); rr.Code != http.StatusOK {
			t.Errorf("held body = %d, want 200", rr.Code)
		}
	}()
	<-started
	// Under this small limit one body waits, so the next is refused at once.
	refused := make(chan struct{}, 2)
	for range 2 {
		held.Go(func() {
			if post("/v1/chat/completions", 80<<10, false).Code == http.StatusServiceUnavailable {
				refused <- struct{}{}
			}
		})
	}
	<-refused
	check("a large body next to a full budget", 80<<10, http.StatusServiceUnavailable, "server_overloaded")
	check("a small body next to a full budget", 100, http.StatusBadRequest, "missing_model")
	// These two read the body themselves, and a body cut short is no parse error.
	for _, path := range []string{"/mcp", "/a2a"} {
		for _, chunked := range []bool{false, true} {
			rr := post(path, 80<<10, chunked)
			if rr.Code != http.StatusServiceUnavailable || rr.Header().Get("Retry-After") != "1" || !strings.Contains(rr.Body.String(), "server_overloaded") {
				t.Errorf("%s next to a full budget, chunked %v = %d %s, want 503 with Retry-After", path, chunked, rr.Code, rr.Body.String())
			}
		}
	}
	close(release)
	held.Wait()
	check("a large body after the release", 80<<10, http.StatusBadRequest, "missing_model")
}

// The gate knows the time of the call, so a short one ends the wait.
func TestInFlightBodyGateKnowsTheTimeOfTheCall(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Server.MaxInFlightBodyBytes = 4 << 20
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, metrics.NewRegistry(), testModelDBPtr(), tenant.NewStore(), nil)
	releaseTestServer(t, srv)
	send := func(size int64, timeout string) (int, time.Duration) {
		req := httptest.NewRequest(http.MethodPost, "/v1/test/hold-body", http.NoBody)
		req.ContentLength = size
		req.Header.Set("x-agentcc-timeout", timeout)
		rr, start := httptest.NewRecorder(), time.Now()
		srv.httpServer.Handler.ServeHTTP(rr, req)
		return rr.Code, time.Since(start)
	}
	var beside sync.Once
	srv.router.Handle(http.MethodPost, "/v1/test/hold-body", func(http.ResponseWriter, *http.Request) {
		beside.Do(func() {
			if code, took := send(3<<20, "200ms"); code != http.StatusRequestTimeout || took > 10*time.Second {
				t.Errorf("a waiting body with 200 ms = %d after %v, want 408", code, took)
			}
		})
	})
	if code, _ := send(4<<20, "60s"); code != http.StatusOK {
		t.Errorf("the first body = %d, want 200", code)
	}
}

// The configuration's maximum for one organization reaches the gate.
func TestInFlightBodyGateOneOrgLeavesRoom(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Server.MaxInFlightBodyBytes, cfg.Server.MaxOrgInFlightBodyBytes = 256<<20, 64<<20
	cfg.Server.MaxRequestBodySize = 1 << 30
	most := cfg.Server.MaxBodyBytesOfOneOrg()
	cfg.Auth = config.AuthConfig{Enabled: true}
	for _, org := range []string{"a", "b"} {
		cfg.Auth.Keys = append(cfg.Auth.Keys, config.AuthKeyConfig{Name: org, Key: "sk-" + org, Owner: org, Metadata: map[string]string{"org_id": org}})
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, metrics.NewRegistry(), testModelDBPtr(), tenant.NewStore(), nil)
	releaseTestServer(t, srv)
	var beside func()
	srv.router.Handle(http.MethodPost, "/v1/test/hold-body", func(http.ResponseWriter, *http.Request) {
		if f := beside; f != nil {
			beside = nil
			f()
		}
	})
	send := func(org string, size int64) int {
		ctx, cancel := context.WithTimeout(t.Context(), 200*time.Millisecond) // not the whole wait
		defer cancel()
		req := httptest.NewRequestWithContext(ctx, http.MethodPost, "/v1/test/hold-body", http.NoBody)
		req.Header.Set("Authorization", "Bearer sk-"+org)
		req.ContentLength = size
		rr := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rr, req)
		return rr.Code
	}
	beside = func() {
		if code := send("a", most/2+1); code == http.StatusOK {
			t.Errorf("a second body of one organization past its maximum of %d = 200", most)
		}
		if code := send("b", most/2+1); code != http.StatusOK {
			t.Errorf("the body of another organization = %d, want 200", code)
		}
	}
	if code := send("a", most/2); code != http.StatusOK {
		t.Errorf("the first body = %d, want 200", code)
	}
}

// Nobody sends a refused batch item again, so an item waits for room also where a
// caller's request is refused at once: here one caller has the only place to wait.
func TestInFlightBodyGateBatchItemWaits(t *testing.T) {
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !answerModelList(w, r) {
			w.Header().Set("Content-Type", "application/json")
			io.WriteString(w, `{"id":"c","object":"chat.completion","model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
		}
	}))
	defer up.Close()
	cfg := config.DefaultConfig()
	cfg.Server.MaxInFlightBodyBytes = 100 << 10
	cfg.Server.MaxOrgInFlightBodyBytes = 25 << 10
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIFormat: "openai", Models: []string{"gpt-4o"}}
	srv := chargeEvidenceGateway(t, cfg)
	started, release := make(chan struct{}), make(chan struct{})
	srv.router.Handle(http.MethodPost, "/v1/test/hold-body", func(http.ResponseWriter, *http.Request) {
		close(started)
		<-release
	})
	large := strings.Repeat("a", 90<<10)
	post := func(path string) int {
		rr := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rr, httptest.NewRequest(http.MethodPost, path, strings.NewReader(large)))
		return rr.Code
	}
	var others sync.WaitGroup
	others.Go(func() { post("/v1/test/hold-body") })
	<-started
	refused := make(chan struct{}, 2)
	for range 2 {
		others.Go(func() {
			if post("/v1/chat/completions") == http.StatusServiceUnavailable {
				refused <- struct{}{}
			}
		})
	}
	<-refused // so the other one waits

	p := srv.newBatchProcessor(nil)
	defer p.Stop()
	b := p.Submit([]*models.ChatCompletionRequest{{
		Model: "gpt-4o", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"` + large + `"`)}},
	}}, 1)
	time.Sleep(200 * time.Millisecond)
	if b.GetCompletedAt() != nil {
		t.Errorf("the item ended before there was room: %+v", b.Results[0])
	}
	close(release)
	others.Wait()
	for end := time.Now().Add(10 * time.Second); b.GetCompletedAt() == nil && time.Now().Before(end); {
		time.Sleep(time.Millisecond)
	}
	if b.GetCompletedAt() == nil || b.Results[0].Status != "success" {
		t.Errorf("the item = %+v, want an answer", b.Results[0])
	}
}

// License auth and delegated chat read the body before the gate. Such a call does
// not wait, and an ordinary one that waited can still stream for longer than the
// read timeout. All three leave their connection usable.
func TestInFlightBodyGateCallsWhoseBodyWasRead(t *testing.T) {
	const readTimeout = 500 * time.Millisecond
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if answerModelList(w, r) {
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		for range 5 {
			io.WriteString(w, `data: {"id":"c","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"content":"a"}}]}`+"\n\n")
			w.(http.Flusher).Flush()
			time.Sleep(readTimeout / 2)
		}
		io.WriteString(w, "data: [DONE]\n\n")
	}))
	t.Cleanup(up.Close)
	license, publicPEM := signLicenseToken(t, "turing_small")
	srv := newDelegated733Server(t, func(cfg *config.Config) {
		cfg.Server.ReadTimeout = readTimeout
		cfg.Server.MaxInFlightBodyBytes = 100 << 10
		cfg.Server.MaxOrgInFlightBodyBytes = 25 << 10
		cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "test", Key: routeTestKey, KeyType: "internal"}}
		cfg.LicenseAuth = config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}
		cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL + "/v1", APIFormat: "openai", Models: []string{"gpt-4o-mini", "turing_small"}}
	})
	readyEpoch733(srv)
	started, release := make(chan struct{}), make(chan struct{})
	srv.router.Handle(http.MethodPost, "/v1/test/hold-body", func(http.ResponseWriter, *http.Request) {
		started <- struct{}{}
		<-release
	})
	gateway := httptest.NewUnstartedServer(srv.httpServer.Handler)
	gateway.Config.ReadTimeout = readTimeout
	gateway.Start()
	t.Cleanup(gateway.Close)

	send := func(client *http.Client, path, body string, header map[string]string) (int, string, error) {
		req, err := http.NewRequest(http.MethodPost, gateway.URL+path, strings.NewReader(body))
		if err != nil {
			return 0, "", err
		}
		req.Header.Set("Content-Type", "application/json")
		for k, v := range header {
			req.Header.Set(k, v)
		}
		resp, err := client.Do(req)
		if err != nil {
			return 0, "", err
		}
		defer resp.Body.Close()
		answer, err := io.ReadAll(resp.Body)
		return resp.StatusCode, string(answer), err
	}
	key := map[string]string{"Authorization": "Bearer " + routeTestKey}
	chat := func(model string) string {
		return `{"model":"` + model + `","stream":true,"messages":[{"role":"user","content":"` + strings.Repeat("a", 60<<10) + `"}]}`
	}
	calls := map[string]func(*http.Client) (int, string, error){
		"license": func(c *http.Client) (int, string, error) {
			return send(c, "/v1/chat/completions", chat("turing_small"), map[string]string{"Authorization": "Bearer " + license})
		},
		"delegated": func(c *http.Client) (int, string, error) {
			body := chat("gpt-4o-mini")
			envelope, grant, _ := signed733(delegated733Route, body, "playground", time.Now().Unix())
			return send(c, delegated733Route, body, map[string]string{auth.EnvelopeHeader: envelope, auth.GrantHeader: grant})
		},
		"ordinary": func(c *http.Client) (int, string, error) {
			return send(c, "/v1/chat/completions", chat("gpt-4o-mini"), key)
		},
	}
	for name, call := range calls {
		t.Run(name, func(t *testing.T) {
			var dials atomic.Int64
			client := &http.Client{Timeout: 10 * time.Second, Transport: &http.Transport{
				DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
					dials.Add(1)
					return new(net.Dialer).DialContext(ctx, network, addr)
				},
			}}
			defer client.CloseIdleConnections()
			whole := func(code int, answer string, err error) {
				t.Helper()
				if err != nil || code != http.StatusOK || !strings.Contains(answer, "[DONE]") {
					t.Errorf("the call = %d %.200s, %v, want a whole stream", code, answer, err)
				}
			}
			var holder sync.WaitGroup
			holder.Go(func() { _, _, _ = send(gateway.Client(), "/v1/test/hold-body", strings.Repeat("a", 100<<10), key) })
			<-started
			if name == "ordinary" {
				time.AfterFunc(readTimeout+200*time.Millisecond, func() { release <- struct{}{} })
				start := time.Now()
				whole(call(client))
				if time.Since(start) < readTimeout {
					t.Error("the call did not wait")
				}
			} else {
				start := time.Now()
				code, answer, err := call(client)
				if err != nil || code != http.StatusServiceUnavailable || !strings.Contains(answer, "server_overloaded") || time.Since(start) > 5*time.Second {
					t.Errorf("without room = %d %.200s, %v after %v, want 503 at once", code, answer, err, time.Since(start))
				}
				release <- struct{}{}
			}
			holder.Wait()
			whole(call(client))
			if n := dials.Load(); n != 1 {
				t.Errorf("%d connections, want one for all calls", n)
			}
		})
	}
}
