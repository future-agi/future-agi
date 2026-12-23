package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/redis/go-redis/v9"
)

// numberedUpstream answers its n-th call with "answer-n", so a response names
// the provider call that produced it.
type numberedUpstream struct{ calls atomic.Int32 }

func (u *numberedUpstream) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if !strings.HasSuffix(r.URL.Path, "/completions") { // the start-up connectivity check
		return
	}
	n := u.calls.Add(1)
	_, _ = io.Copy(io.Discard, r.Body)
	w.Header().Set("Content-Type", "application/json")
	fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":"gpt-5.5","choices":[{"index":0,"message":{"role":"assistant","content":"answer-%d"},"text":"answer-%d","finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`, n, n)
}

// responseCacheBackends runs f with the in-process store and, when
// TEST_REDIS_ADDR is set, with Redis.
func responseCacheBackends(t *testing.T, f func(t *testing.T, backend cache.Backend)) {
	t.Run("memory", func(t *testing.T) { f(t, cache.NewMemoryBackend(cache.NewStore(1000))) })
	t.Run("redis", func(t *testing.T) {
		addr := os.Getenv("TEST_REDIS_ADDR")
		if addr == "" {
			t.Skip("TEST_REDIS_ADDR not set")
		}
		prefix := fmt.Sprintf("agentcc-test:response-cache-key:%d:", time.Now().UnixNano())
		backend, err := cache.NewRedisBackend(addr, "", 0, prefix, false, 2, 2*time.Second)
		if err != nil {
			t.Fatalf("redis at %s: %v", addr, err)
		}
		t.Cleanup(func() {
			backend.Close()
			client := redis.NewClient(&redis.Options{Addr: addr})
			defer client.Close()
			iter := client.Scan(context.Background(), 0, prefix+"*", 100).Iterator()
			for iter.Next(context.Background()) {
				client.Del(context.Background(), iter.Val())
			}
		})
		f(t, backend)
	})
}

// cacheAsk sends body and returns the cache status and the response body.
func cacheAsk(t *testing.T, srv *Server, path, body string) (string, string) {
	t.Helper()
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer sk-agentcc-cached")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("status %d: %s", w.Code, w.Body.String())
	}
	return w.Header().Get("x-agentcc-cache"), w.Body.String()
}

// A request is answered from the cache only by the answer to a request with
// the same settings, known to the gateway or not. Labels that cannot change
// the answer do not cost a hit.
func TestResponseCacheKeyCoversEverySetting(t *testing.T) {
	const chat = `{"model":"gpt-5.5","messages":[{"role":"user","content":"hello"}]%s}`
	for _, tc := range []struct{ name, first, second, want string }{
		{"reasoning_effort", `,"reasoning_effort":"low"`, `,"reasoning_effort":"high"`, "miss"},
		{"top_k", `,"top_k":1`, `,"top_k":50`, "miss"},
		{"stop", `,"stop":["a"]`, `,"stop":["b"]`, "miss"},
		{"presence_penalty", `,"presence_penalty":0`, `,"presence_penalty":2`, "miss"},
		{"frequency_penalty", `,"frequency_penalty":0`, `,"frequency_penalty":2`, "miss"},
		{"logit_bias", `,"logit_bias":{"50":-100}`, `,"logit_bias":{"50":100}`, "miss"},
		{"a setting the gateway does not know", `,"new_setting":1`, `,"new_setting":2`, "miss"},
		{"a setting only one request sends", ``, `,"top_k":50`, "miss"},
		{"provider", `,"provider":{"order":["a"]}`, `,"provider":{"order":["b"]}`, "miss"},
		{"models", ``, `,"models":["gpt-4o"]`, "miss"},
		{"the same settings in another order", `,"top_k":1,"stop":"a"`, `,"stop":"a","top_k":1`, "hit_exact"},
		{"user", `,"user":"a"`, `,"user":"b"`, "hit_exact"},
		{"metadata", `,"metadata":{"request":"1"}`, `,"metadata":{"request":"2"}`, "hit_exact"},
		{"safety_identifier", `,"safety_identifier":"a"`, `,"safety_identifier":"b"`, "hit_exact"},
		{"prompt_cache_key", `,"prompt_cache_key":"a"`, `,"prompt_cache_key":"b"`, "hit_exact"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			responseCacheBackends(t, func(t *testing.T, backend cache.Backend) {
				up := &numberedUpstream{}
				upSrv := httptest.NewServer(up)
				defer upSrv.Close()
				srv := cacheTestServer(t, upSrv, cacheplugin.New(backend, time.Minute), 0)

				first := fmt.Sprintf(chat, tc.first)
				if status, _ := cacheAsk(t, srv, "/v1/chat/completions", first); status != "miss" {
					t.Fatalf("first request: cache status %q, want miss", status)
				}
				if status, body := cacheAsk(t, srv, "/v1/chat/completions", first); status != "hit_exact" || !strings.Contains(body, "answer-1") {
					t.Fatalf("the same request again: %q %s, want hit_exact and answer-1", status, body)
				}
				status, body := cacheAsk(t, srv, "/v1/chat/completions", fmt.Sprintf(chat, tc.second))
				wantAnswer := "answer-2"
				if tc.want == "hit_exact" {
					wantAnswer = "answer-1"
				}
				if status != tc.want || !strings.Contains(body, wantAnswer) {
					t.Errorf("second request: %q %s, want %s and %s", status, body, tc.want, wantAnswer)
				}
			})
		})
	}
}

// Two requests that ask for different providers each get the answer of the
// provider they asked for.
func TestResponseCacheKeepsProvidersApart(t *testing.T) {
	org := managedOrg()
	org.Cache = &tenant.CacheConfig{Enabled: true, Semantic: &tenant.SemanticCacheConfig{Enabled: true}}
	g := newRoutingGateway(t, org)
	withOrderedCatalog(t, g)
	plugin := cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute)
	plugin.SetSemanticStoreFromConcrete(cache.NewSemanticStore(100))
	h := g.srv.handlers
	h.engine = pipeline.NewEngine(plugin, h.engine.Plugin("cost"), h.engine.Plugin("credits"))

	for i, step := range []struct{ provider, cache string }{
		{"fast", "miss"}, {"mid", "miss"}, {"fast", "hit_exact"}, {"mid", "hit_exact"},
	} {
		w := g.chat(t, body(managedModel, `"provider":{"order":["`+step.provider+`"]}`))
		if got := w.Header().Get("x-agentcc-cache"); w.Code != http.StatusOK || got != step.cache {
			t.Fatalf("request %d for %s: %d %q, want 200 %s: %s", i+1, step.provider, w.Code, got, step.cache, w.Body)
		}
		if step.cache == "miss" && pinnedOrder(t, g)[0] != step.provider {
			t.Errorf("request %d for %s went to %v", i+1, step.provider, pinnedOrder(t, g))
		}
	}
	if n := len(g.openrouter.received()); n != 2 {
		t.Errorf("%d provider calls, want 2", n)
	}
}

// The text match behind the exact one answers only for the same words in the
// same order, whatever the length of the prompt around them.
func TestResponseCacheTextMatchKeepsTheQuestion(t *testing.T) {
	long := strings.Repeat("Read the customer transcript with care and keep every fact as it was written. ", 40)
	sixteen := func(word string) string {
		return "please look at the table below and tell me which of the listed cities has the " + word + " population"
	}
	for _, tc := range []struct {
		name, first, second, want string
	}{
		{"another unit", "convert 5 dollars to euros", "convert 5 dollars to rupees", "miss"},
		{"a negation", "summarise this text for me", "do not summarise this text for me", "miss"},
		{"a number in words", "write three lines about rain", "write five lines about rain", "miss"},
		{"an opposite in 16 words", sixteen("biggest"), sixteen("smallest"), "miss"},
		{"an opposite in a long prompt", long + "Name the biggest risk.", long + "Name the smallest risk.", "miss"},
		{"a comparison", "is x > y", "is x < y", "miss"},
		{"a decimal", "round 1.5 up", "round 15 up", "miss"},
		{"an operator", "simplify a-b", "simplify a+b", "miss"},
		{"a mark before a word", "explain !ready", "explain ready", "miss"},
		{"a question and a statement", "it is ready?", "it is ready.", "miss"},
		{"case", "What is the capital of France", "what is the CAPITAL of france", "hit_semantic"},
		{"spaces", "what is the capital of France", "  what is  the   capital of France ", "hit_semantic"},
		{"a full stop at the end", "name the capital of France", "name the capital of France.", "hit_semantic"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			responseCacheBackends(t, func(t *testing.T, backend cache.Backend) {
				up := &numberedUpstream{}
				upSrv := httptest.NewServer(up)
				defer upSrv.Close()
				plugin := cacheplugin.New(backend, time.Minute)
				plugin.SetSemanticStoreFromConcrete(cache.NewSemanticStore(1000))
				srv := cacheTestServer(t, upSrv, plugin, 0)
				ask := func(prompt string) (string, string) {
					content, _ := json.Marshal(prompt)
					return cacheAsk(t, srv, "/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":`+string(content)+`}]}`)
				}
				ask(tc.first)
				status, body := ask(tc.second)
				wantAnswer := "answer-2"
				if tc.want == "hit_semantic" {
					wantAnswer = "answer-1"
				}
				if status != tc.want || !strings.Contains(body, wantAnswer) {
					t.Errorf("%q after %q: %q %s, want %s and %s", tc.second, tc.first, status, body, tc.want, wantAnswer)
				}
			})
		})
	}
}

// A completion's list of prompts gets one answer for each prompt. It must not
// share an entry with the one prompt that its joined text spells.
func TestResponseCacheKeepsCompletionPromptListsApart(t *testing.T) {
	for _, first := range []string{`["a","b"]`, `[1,2]`} {
		t.Run(first, func(t *testing.T) {
			up := &numberedUpstream{}
			upSrv := httptest.NewServer(up)
			defer upSrv.Close()
			srv := cacheTestServer(t, upSrv, cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute), 0)
			joined := `"a\nb"`
			if first == `[1,2]` {
				joined = `"[1,2]"`
			}
			cacheAsk(t, srv, "/v1/completions", `{"model":"gpt-5.5","prompt":`+first+`}`)
			status, body := cacheAsk(t, srv, "/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":`+joined+`}]}`)
			if status != "miss" || !strings.Contains(body, "answer-2") {
				t.Errorf("chat request got the list's answer: %q %s", status, body)
			}
		})
	}
}
