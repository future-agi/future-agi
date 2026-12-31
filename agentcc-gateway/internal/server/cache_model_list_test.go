package server

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
)

// A key limited to some models pays for a repeated question once, also when the
// provider answers with a dated name of the model.
func TestResponseCacheServesAKeyWithAModelList(t *testing.T) {
	const ask = `{"model":"gpt-5.5","messages":[{"role":"user","content":"hello"}]}`
	var calls atomic.Int32
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/chat/completions") { // the start-up connectivity check
			return
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":"gpt-5.5-2026-04-23","choices":[{"index":0,"message":{"role":"assistant","content":"answer-%d"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`, calls.Add(1))
	}))
	defer up.Close()
	srv := cacheTestServer(t, up, cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute), 0, "gpt-5.5")

	if status, _ := cacheAsk(t, srv, "/v1/chat/completions", ask); status != "miss" {
		t.Fatalf("first request: cache status %q, want miss", status)
	}
	if status, body := cacheAsk(t, srv, "/v1/chat/completions", ask); status != "hit_exact" || !strings.Contains(body, "answer-1") || calls.Load() != 1 {
		t.Errorf("the same request again: %q after %d calls, want hit_exact after 1: %s", status, calls.Load(), body)
	}
}
