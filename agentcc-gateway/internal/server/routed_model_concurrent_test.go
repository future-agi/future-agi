package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// loggedModelRecorder keeps, per request tag, the model the request log reads off rc
// once the request path is done.
type loggedModelRecorder struct {
	mu       sync.Mutex
	recorded map[string][]string // tag -> rc.Request.Model, then each attempt's model
}

func (c *loggedModelRecorder) Name() string  { return "model-recorder" }
func (c *loggedModelRecorder) Priority() int { return 900 }
func (c *loggedModelRecorder) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (c *loggedModelRecorder) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if rc.Request == nil || len(rc.Request.Messages) == 0 {
		return pipeline.ResultContinue()
	}
	var tag string
	_ = json.Unmarshal(rc.Request.Messages[0].Content, &tag)
	rows := []string{rc.Request.Model}
	for _, a := range rc.AttemptsSnapshot() {
		rows = append(rows, a.Model)
	}
	c.mu.Lock()
	c.recorded[tag] = rows
	c.mu.Unlock()
	return pipeline.ResultContinue()
}

// Many concurrent requests through routing and failover, each target with its
// own model override, must never log a model other than the one the serving
// upstream received.
func TestConcurrentRoutedRequestsLogTheModelTheySent(t *testing.T) {
	var mu sync.Mutex
	sent := map[string][]string{} // tag -> models received, in order, per upstream hit
	serve := func(failEvery int) *httptest.Server {
		s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var req models.ChatCompletionRequest
			_ = json.NewDecoder(r.Body).Decode(&req)
			var tag string
			if len(req.Messages) > 0 {
				_ = json.Unmarshal(req.Messages[0].Content, &tag)
			}
			mu.Lock()
			sent[tag] = append(sent[tag], req.Model)
			mu.Unlock()
			var n int
			fmt.Sscanf(tag, "t%d", &n)
			w.Header().Set("Content-Type", "application/json")
			if failEvery > 0 && n%failEvery == 0 {
				w.WriteHeader(http.StatusBadGateway)
				_, _ = w.Write([]byte(`{"error":{"message":"down","type":"server_error"}}`))
				return
			}
			fmt.Fprintf(w, `{"id":"c1","object":"chat.completion","created":1,"model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}}`, req.Model)
		}))
		t.Cleanup(s.Close)
		return s
	}
	first, second := serve(3), serve(0)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "conc", Key: attemptsKey, Owner: "t", KeyType: "internal",
		Metadata: map[string]string{"org_id": "org-conc"}}}
	cfg.Providers["first"] = config.ProviderConfig{BaseURL: first.URL, APIKey: "dummy", APIFormat: "openai", Models: []string{"gpt-4o", "model-a"}}
	cfg.Providers["second"] = config.ProviderConfig{BaseURL: second.URL, APIKey: "dummy", APIFormat: "openai", Models: []string{"gpt-4o", "model-b"}}
	cfg.Routing.DefaultStrategy = "round-robin"
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"gpt-4o": {
		{Provider: "first", Weight: 1, ModelOverride: "model-a"},
		{Provider: "second", Weight: 1, ModelOverride: "model-b"},
	}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	keyStore := auth.NewKeyStore(cfg.Auth)
	rec := &loggedModelRecorder{recorded: map[string][]string{}}
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keyStore, true), rec), keyStore, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	fo := routing.NewFailover(config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{http.StatusBadGateway}}, registry.Router(), nil, nil)
	srv.handlers.failover.Store(fo)

	const requests = 200
	var wg sync.WaitGroup
	codes := make([]int, requests)
	for i := 0; i < requests; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			body := fmt.Sprintf(`{"model":"gpt-4o","messages":[{"role":"user","content":"t%d"}]}`, i)
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("Authorization", "Bearer "+attemptsKey)
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			codes[i] = w.Code
		}(i)
	}
	done := make(chan struct{})
	go func() { wg.Wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(60 * time.Second):
		t.Fatal("requests did not finish")
	}

	mu.Lock()
	defer mu.Unlock()
	rec.mu.Lock()
	defer rec.mu.Unlock()
	failedOver := 0
	for i := 0; i < requests; i++ {
		tag := fmt.Sprintf("t%d", i)
		if len(sent[tag]) > 1 {
			failedOver++
		}
		if codes[i] != http.StatusOK {
			t.Errorf("%s: status %d", tag, codes[i])
			continue
		}
		hits, logged := sent[tag], rec.recorded[tag]
		if len(hits) == 0 || len(logged) == 0 {
			t.Errorf("%s: upstream saw %v, log has %v", tag, hits, logged)
			continue
		}
		if got, want := logged[0], hits[len(hits)-1]; got != want {
			t.Errorf("%s: logged model %q, but the serving upstream received %q (hits %v)", tag, got, want, hits)
		}
		if len(logged)-1 != len(hits) {
			t.Errorf("%s: %d attempts logged for %d upstream hits", tag, len(logged)-1, len(hits))
			continue
		}
		for j, h := range hits {
			if logged[j+1] != h {
				t.Errorf("%s: attempt %d logged model %q, upstream received %q", tag, j, logged[j+1], h)
			}
		}
	}
	if failedOver == 0 {
		t.Error("no request failed over, so the test did not exercise a second selection")
	}
}
