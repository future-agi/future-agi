package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
)

// ttlProbe holds the one entry used by a chat and measures its lifetime on a
// clock advanced between requests.
type ttlProbe struct {
	key      string
	response *models.ChatCompletionResponse
	now      time.Duration
	expires  time.Duration
	ttl      time.Duration
}

func (p *ttlProbe) Get(key string) (*models.ChatCompletionResponse, bool) {
	if key != p.key || p.response == nil || p.now >= p.expires {
		return nil, false
	}
	resp := *p.response
	return &resp, true
}

func (p *ttlProbe) Set(key string, response *models.ChatCompletionResponse, ttl time.Duration) {
	p.key, p.response, p.ttl, p.expires = key, response, ttl, p.now+ttl
}

func (p *ttlProbe) Delete(key string) {
	if p.key == key {
		p.response = nil
	}
}

func checkChatCacheTTL(t *testing.T, headers map[string]string, want time.Duration) {
	t.Helper()
	up := &dialectUpstream{reply: "answer"}
	upSrv := httptest.NewServer(up)
	defer upSrv.Close()
	store := &ttlProbe{}
	srv := cacheTestServer(t, upSrv, cacheplugin.New(store, time.Minute), 3600)
	send := func(elapsed time.Duration, calls int) {
		t.Helper()
		store.now = elapsed
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"gpt-5.5","messages":[{"role":"user","content":"hello"}]}`))
		for k, v := range headers {
			req.Header.Set(k, v)
		}
		req.Header.Set("Authorization", "Bearer sk-agentcc-cached")
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusOK || up.served() != calls {
			t.Fatalf("at %v: status %d, provider calls %d; want 200 and %d", elapsed, w.Code, up.served(), calls)
		}
	}
	send(0, 1)
	if store.ttl != want {
		t.Fatalf("stored TTL %v, want %v", store.ttl, want)
	}
	send(want-time.Millisecond, 1)
	send(want+time.Millisecond, 2)
}

func TestChatCacheTTLHeader(t *testing.T) {
	for _, tc := range []struct {
		value string
		want  time.Duration
	}{
		{"1", cacheplugin.MinCacheTTL}, {"1s", cacheplugin.MinCacheTTL}, {"", time.Hour},
		{"9223372037", cacheplugin.MaxCacheTTL}, {"invalid", time.Hour}, {"0", cacheplugin.MinCacheTTL},
	} {
		t.Run("header="+tc.value, func(t *testing.T) {
			headers := map[string]string{}
			if tc.value != "" {
				headers["x-agentcc-cache-ttl"] = tc.value
			}
			checkChatCacheTTL(t, headers, tc.want)
		})
	}
}

// Run with GATEWAY_SDK_PYTHON pointing to an environment with fi.gateway.
func TestChatCacheTTLFromPythonSDK(t *testing.T) {
	py := os.Getenv("GATEWAY_SDK_PYTHON")
	if py == "" {
		t.Skip("GATEWAY_SDK_PYTHON unset")
	}
	const script = `
import json
from fi.gateway._gateway_config import CacheConfig, GatewayConfig, create_headers
print(json.dumps([GatewayConfig(cache=CacheConfig(ttl=1)).to_headers(), create_headers(cache_ttl=1)]))
`
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, py, "-I", "-c", script).Output()
	if err != nil {
		t.Fatalf("building SDK headers: %v", err)
	}
	var headers []map[string]string
	if err := json.Unmarshal(out, &headers); err != nil || len(headers) != 2 {
		t.Fatal("expected headers from both SDK entry points")
	}
	for i, name := range []string{"GatewayConfig", "create_headers"} {
		t.Run(name, func(t *testing.T) {
			checkChatCacheTTL(t, headers[i], time.Second)
		})
	}
}
