package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/plugins/validation"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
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
	// The full stop leaves only the text match to answer the last request.
	const chat = `{"model":"gpt-5.5","messages":[{"role":"user","content":"hello"}]%s}`
	const sameWords = `{"model":"gpt-5.5","messages":[{"role":"user","content":"hello."}]%s}`
	for _, tc := range []struct{ name, first, second, want string }{
		{"reasoning_effort", `,"reasoning_effort":"low"`, `,"reasoning_effort":"high"`, "miss"},
		{"top_k", `,"top_k":1`, `,"top_k":50`, "miss"},
		{"stop", `,"stop":["a"]`, `,"stop":["b"]`, "miss"},
		{"presence_penalty", `,"presence_penalty":0`, `,"presence_penalty":2`, "miss"},
		{"frequency_penalty", `,"frequency_penalty":0`, `,"frequency_penalty":2`, "miss"},
		{"logit_bias", `,"logit_bias":{"50":-100}`, `,"logit_bias":{"50":100}`, "miss"},
		{"web_search_options", `,"web_search_options":{"search_context_size":"low"}`, `,"web_search_options":{"search_context_size":"high"}`, "miss"},
		{"a setting the gateway does not know", `,"new_setting":1`, `,"new_setting":2`, "miss"},
		{"a setting only one request sends", ``, `,"top_k":50`, "miss"},
		{"provider", `,"provider":{"order":["a"]}`, `,"provider":{"order":["b"]}`, "miss"},
		{"models", ``, `,"models":["gpt-4o"]`, "miss"},
		{"route", ``, `,"route":"fallback"`, "miss"},
		{"plugins", `,"plugins":[{"id":"web"}]`, `,"plugins":[{"id":"file-parser"}]`, "miss"},
		{"transforms", ``, `,"transforms":["middle-out"]`, "miss"},
		{"an empty provider object", ``, `,"provider":{}`, "hit_exact"},
		{"functions only one request sends", ``, `,"functions":[{"name":"a"}]`, "miss"},
		{"functions", `,"functions":[{"name":"a"}]`, `,"functions":[{"name":"b"}]`, "miss"},
		{"function_call only one request sends", ``, `,"function_call":"none"`, "miss"},
		{"function_call", `,"function_call":"none"`, `,"function_call":"auto"`, "miss"},
		{"the same settings in another order", `,"top_k":1,"stop":"a"`, `,"stop":"a","top_k":1`, "hit_exact"},
		{"user", `,"user":"a"`, `,"user":"b"`, "hit_exact"},
		{"metadata", `,"metadata":{"request":"1"}`, `,"metadata":{"request":"2"}`, "hit_exact"},
		{"safety_identifier", `,"safety_identifier":"a"`, `,"safety_identifier":"b"`, "hit_exact"},
		{"prompt_cache_key", `,"prompt_cache_key":"a"`, `,"prompt_cache_key":"b"`, "hit_exact"},
		{"trace_id", `,"trace_id":"a"`, `,"trace_id":"b"`, "hit_exact"},
		{"a trace_id only one request sends", ``, `,"trace_id":"a"`, "hit_exact"},
		{"request_id", `,"request_id":"a"`, `,"request_id":"b"`, "hit_exact"},
		{"x_request_id", `,"x_request_id":"a"`, `,"x_request_id":"b"`, "hit_exact"},
		{"conversation_id", `,"conversation_id":"a"`, `,"conversation_id":"b"`, "hit_exact"},
		{"trace", `,"trace":{"id":"a"}`, `,"trace":{"id":"b"}`, "hit_exact"},
		{"tags", `,"tags":["a"]`, `,"tags":["b"]`, "hit_exact"},
		{"caller_ref", `,"caller_ref":"a"`, `,"caller_ref":"b"`, "hit_exact"},
		{"litellm_metadata", `,"litellm_metadata":{"a":"1"}`, `,"litellm_metadata":{"a":"2"}`, "hit_exact"},
		{"store", `,"store":true`, `,"store":false`, "hit_exact"},
		{"prompt_cache_retention", ``, `,"prompt_cache_retention":"24h"`, "hit_exact"},
		{"service_tier auto", ``, `,"service_tier":"auto"`, "hit_exact"},
		{"service_tier default", `,"service_tier":"default"`, ``, "hit_exact"},
		{"service_tier flex", ``, `,"service_tier":"flex"`, "miss"},
		{"service_tier priority", `,"service_tier":"default"`, `,"service_tier":"priority"`, "miss"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			responseCacheBackends(t, func(t *testing.T, backend cache.Backend) {
				up := &numberedUpstream{}
				upSrv := httptest.NewServer(up)
				defer upSrv.Close()
				plugin := cacheplugin.New(backend, time.Minute)
				plugin.SetSemanticStoreFromConcrete(cache.NewSemanticStore(100))
				srv := cacheTestServer(t, upSrv, plugin, 0)

				first := fmt.Sprintf(chat, tc.first)
				if status, _ := cacheAsk(t, srv, "/v1/chat/completions", first); status != "miss" {
					t.Fatalf("first request: cache status %q, want miss", status)
				}
				if status, body := cacheAsk(t, srv, "/v1/chat/completions", first); status != "hit_exact" || !strings.Contains(body, "answer-1") {
					t.Fatalf("the same request again: %q %s, want hit_exact and answer-1", status, body)
				}
				wantText, wantAnswers := "miss", [2]string{"answer-2", "answer-3"}
				if tc.want == "hit_exact" {
					wantText, wantAnswers = "hit_semantic", [2]string{"answer-1", "answer-1"}
				}
				status, body := cacheAsk(t, srv, "/v1/chat/completions", fmt.Sprintf(sameWords, tc.second))
				if status != wantText || !strings.Contains(body, wantAnswers[0]) {
					t.Errorf("second request, same words: %q %s, want %s and %s", status, body, wantText, wantAnswers[0])
				}
				if tc.want == "miss" {
					// The text match would now answer from that entry: ask a
					// server that has only the exact one.
					srv = cacheTestServer(t, upSrv, cacheplugin.New(backend, time.Minute), 0)
				}
				status, body = cacheAsk(t, srv, "/v1/chat/completions", fmt.Sprintf(chat, tc.second))
				if status != tc.want || !strings.Contains(body, wantAnswers[1]) {
					t.Errorf("second request: %q %s, want %s and %s", status, body, tc.want, wantAnswers[1])
				}
			})
		})
	}
}

// Two requests that ask for different providers each get the answer of the
// provider they asked for.
func TestResponseCacheKeepsProvidersApart(t *testing.T) {
	org := managedOrg()
	org.Cache = &tenant.CacheConfig{Enabled: true, Semantic: &tenant.SemanticCacheConfig{Enabled: new(true)}}
	g := newRoutingGateway(t, org)
	withOrderedCatalog(t, g)
	plugin := cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute)
	plugin.SetSemanticStoreFromConcrete(cache.NewSemanticStore(100))
	h := g.srv.handlers
	h.engine = pipeline.NewEngine(plugin, h.engine.Plugin("cost"), h.engine.Plugin("credits"))

	for i, step := range []struct{ field, provider, cache string }{
		{"order", "fast", "miss"}, {"order", "mid", "miss"}, {"order", "fast", "hit_exact"}, {"order", "mid", "hit_exact"},
		{"only", "fast", "miss"}, {"only", "mid", "miss"}, {"only", "fast", "hit_exact"}, {"only", "mid", "hit_exact"},
	} {
		w := g.chat(t, body(managedModel, `"provider":{"`+step.field+`":["`+step.provider+`"]}`))
		if got := w.Header().Get("x-agentcc-cache"); w.Code != http.StatusOK || got != step.cache {
			t.Fatalf("request %d for %s: %d %q, want 200 %s: %s", i+1, step.provider, w.Code, got, step.cache, w.Body)
		}
		if step.cache == "miss" && pinnedOrder(t, g)[0] != step.provider {
			t.Errorf("request %d for %s went to %v", i+1, step.provider, pinnedOrder(t, g))
		}
	}
	if n := len(g.openrouter.received()); n != 4 {
		t.Errorf("%d provider calls, want 4", n)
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
		{"a factorial", "what is 5!", "what is 5", "miss"},
		{"case", "What is the capital of France", "what is the CAPITAL of france", "hit_semantic"},
		{"spaces", "what is the capital of France", "  what is  the   capital of France ", "hit_semantic"},
		{"a full stop at the end", "name the capital of France", "name the capital of France.", "hit_semantic"},
		{"a question mark at the end", "how do i reset my password?", "how do i reset my password", "hit_semantic"},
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

// twoProviderCacheServer serves gpt-5.5 from providers a and b, which answer
// with their names, through both cache layers. calls counts provider calls.
func twoProviderCacheServer(t *testing.T, change func(*config.Config), redisClients ...*redisstate.Client) (srv *Server, calls *atomic.Int32) {
	t.Helper()
	calls = new(atomic.Int32)
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "cached", Key: "sk-agentcc-cached", Owner: "user", KeyType: "internal", Metadata: map[string]string{"org_id": "org-cache"}}}
	for _, name := range []string{"a", "b"} {
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method != http.MethodPost { // the start-up connectivity check
				return
			}
			calls.Add(1)
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":"gpt-5.5","choices":[{"index":0,"message":{"role":"assistant","content":"from-%s"},"finish_reason":"stop"}]}`, name)
		}))
		t.Cleanup(up.Close)
		cfg.Providers[name] = config.ProviderConfig{BaseURL: up.URL, APIKey: "k", APIFormat: "openai", Models: []string{"gpt-5.5"}}
	}
	change(cfg)
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	tenants := tenant.NewStore()
	tenants.Set("org-cache", &tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true, Semantic: &tenant.SemanticCacheConfig{Enabled: new(true)}}})
	plugin := cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute)
	plugin.SetSemanticStoreFromConcrete(cache.NewSemanticStore(100))
	srv = New(cfg, "", registry, pipeline.NewEngine(plugin), nil, nil, nil, nil, testModelDBPtr(), tenants, nil, redisClients...)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, calls
}

// A caller can name the provider before the model. The provider gets the bare
// name, but each request gets the answer of the provider that it names, on
// every endpoint that the cache covers.
func TestResponseCacheKeepsNamedProvidersApart(t *testing.T) {
	chat := func(model, prompt string) (string, string) {
		return "/v1/chat/completions", `{"model":"` + model + `","max_tokens":16,"messages":[{"role":"user","content":"` + prompt + `"}]}`
	}
	for _, owner := range []string{"gateway", "organization"} {
		t.Run("providers of the "+owner, func(t *testing.T) {
			srv, calls := twoProviderCacheServer(t, func(cfg *config.Config) {
				cfg.OrgProviders.AllowPrivateURLs = true
				if owner == "organization" {
					cfg.Auth.Keys[0].KeyType = "byok"
				}
			})
			if owner == "organization" {
				org := *srv.handlers.tenantStore.Get("org-cache")
				org.Providers = map[string]*tenant.ProviderConfig{}
				for _, name := range []string{"a", "b"} {
					org.Providers[name] = &tenant.ProviderConfig{Enabled: true, APIKey: "org-" + name, Models: []string{"gpt-5.5"}}
				}
				srv.handlers.tenantStore.Set("org-cache", &org)
			}
			for i, step := range []struct{ model, prompt, cache, answer string }{
				{"a/gpt-5.5", "hello", "miss", "from-a"},
				{"b/gpt-5.5", "hello.", "miss", "from-b"},
				{"b/gpt-5.5", "hello", "hit_semantic", "from-b"},
				{"a/gpt-5.5", "hello", "hit_exact", "from-a"},
				{"gpt-5.5", "hello", "miss", "from-"},
				{"gpt-5.5", "hello", "hit_exact", "from-"},
			} {
				path, body := chat(step.model, step.prompt)
				if status, answer := cacheAsk(t, srv, path, body); status != step.cache || !strings.Contains(answer, step.answer) {
					t.Errorf("request %d %+v: %q %s", i+1, step, status, answer)
				}
			}
			if got := calls.Load(); got != 3 {
				t.Errorf("%d provider calls, want 3", got)
			}
			for _, name := range []string{"a", "b"} {
				for path, body := range map[string]string{
					"/v1/completions": `{"model":"` + name + `/gpt-5.5","max_tokens":16,"prompt":"hello"}`,
					"/v1/messages":    `{"model":"` + name + `/gpt-5.5","max_tokens":16,"messages":[{"role":"user","content":"hello"}]}`,
					"/v1beta/models/gpt-5.5:generateContent?provider=" + name: `{"contents":[{"role":"user","parts":[{"text":"hello"}]}],"generationConfig":{"maxOutputTokens":16}}`,
				} {
					if status, answer := cacheAsk(t, srv, path, body); !strings.Contains(answer, "from-"+name) {
						t.Errorf("%s for %s: %q %s", path, name, status, answer)
					}
				}
			}
		})
	}
}

// "a/gpt-5.5" and "gpt-5.5" are one request when both names can only go to
// provider a, whichever name comes first, on every endpoint that the cache covers.
func TestResponseCacheSharesAModelWithItsOnlyProvider(t *testing.T) {
	const chat, completions, messages, genai = "/v1/chat/completions", "/v1/completions", "/v1/messages", "/v1beta/models/gpt-5.5:generateContent"
	ask := func(t *testing.T, srv *Server, path, model, prompt string) (string, string) {
		t.Helper()
		body := `{"model":"` + model + `","max_tokens":16,"messages":[{"role":"user","content":"` + prompt + `"}]}`
		switch path {
		case completions:
			body = `{"model":"` + model + `","max_tokens":16,"prompt":"` + prompt + `"}`
		case genai:
			body = `{"contents":[{"role":"user","parts":[{"text":"` + prompt + `"}]}],"generationConfig":{"maxOutputTokens":16}}`
			if provider, _, named := strings.Cut(model, "/"); named {
				path += "?provider=" + provider
			}
		}
		return cacheAsk(t, srv, path, body)
	}
	for _, tc := range []struct {
		name            string
		ownKey          bool // the providers are the organization's, not the gateway's
		modelsOfB       []string
		mapTo, orgMapTo string
		want            string
	}{
		{"one provider of the gateway", false, []string{"other"}, "", "", "hit_exact"},
		{"one provider of the organization", true, []string{"other"}, "", "", "hit_exact"},
		{"two of the gateway", false, []string{"gpt-5.5"}, "", "", "miss"},
		{"two of the organization", true, []string{"gpt-5.5"}, "", "", "miss"},
		{"the gateway maps the bare name to another", false, []string{"other"}, "b", "", "miss"},
		{"the organization maps the bare name to another", true, []string{"other", "third"}, "", "b", "miss"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv, _ := twoProviderCacheServer(t, func(cfg *config.Config) {
				cfg.OrgProviders.AllowPrivateURLs = true
				if tc.ownKey {
					cfg.Auth.Keys[0].KeyType = "byok"
				} else {
					b := cfg.Providers["b"]
					b.Models = tc.modelsOfB
					cfg.Providers["b"] = b
				}
				if tc.mapTo != "" {
					cfg.ModelMap = map[string]string{"gpt-5.5": tc.mapTo}
				}
			})
			if tc.ownKey {
				org := *srv.handlers.tenantStore.Get("org-cache")
				org.Providers = map[string]*tenant.ProviderConfig{
					"a": {Enabled: true, APIKey: "org-a", Models: []string{"gpt-5.5"}},
					"b": {Enabled: true, APIKey: "org-b", Models: tc.modelsOfB},
				}
				if tc.orgMapTo != "" {
					org.ModelMap = map[string]string{"gpt-5.5": tc.orgMapTo}
				}
				srv.handlers.tenantStore.Set("org-cache", &org)
			}
			for i, path := range []string{chat, completions, messages, genai} {
				for _, names := range [][2]string{{"a/gpt-5.5", "gpt-5.5"}, {"gpt-5.5", "a/gpt-5.5"}} {
					prompt := fmt.Sprintf("question %d for %s", i, names[0])
					if status, _ := ask(t, srv, path, names[0], prompt); status != "miss" {
						t.Fatalf("%s: %s first: %q, want miss", path, names[0], status)
					}
					if status, body := ask(t, srv, path, names[1], prompt); status != tc.want {
						t.Errorf("%s: %s after %s: %q %s, want %s", path, names[1], names[0], status, body, tc.want)
					}
				}
			}
			// Chat and completions share an entry under the same name too.
			ask(t, srv, chat, "a/gpt-5.5", "both")
			if status, body := ask(t, srv, completions, "a/gpt-5.5", "both"); status != "hit_exact" {
				t.Errorf("a completion after the same chat: %q %s, want hit_exact", status, body)
			}
		})
	}
}

// queuedJobCacheServer is twoProviderCacheServer with its jobs kept in Redis, so
// that each one is resolved again when it runs.
func queuedJobCacheServer(t *testing.T, change func(*config.Config)) *Server {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, Timeout: 2 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = client.Close() })
	srv, _ := twoProviderCacheServer(t, func(cfg *config.Config) {
		cfg.Redis.Prefix = fmt.Sprintf("agentcc-test:queued-job:%d:", time.Now().UnixNano())
		change(cfg)
	}, client)
	return srv
}

// cacheJob runs body as a queued job for model with what its submit stored in
// metadata, and returns the cache status and the job. The status is empty when
// the job did not complete.
func cacheJob(t *testing.T, srv *Server, model, body string, metadata map[string]string) (status, answer string) {
	t.Helper()
	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(body), &req); err != nil {
		t.Fatal(err)
	}
	req.Model = model
	job := &async.Job{
		ID: async.GenerateJobID(), Status: async.StatusQueued, OrgID: "org-cache", EndpointType: "chat",
		Request: &req, Metadata: metadata, CreatedAt: time.Now(), TTL: time.Minute, ExpiresAt: time.Now().Add(time.Hour),
	}
	if err := srv.asyncWorker.Submit(job); err != nil {
		t.Fatal(err)
	}
	var done *async.Job
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); time.Sleep(5 * time.Millisecond) {
		if done = srv.handlers.asyncStore.Get(job.ID); done != nil && (done.Status == async.StatusCompleted || done.Status == async.StatusFailed) {
			break
		}
	}
	raw, _ := json.Marshal(done)
	if done != nil && done.Status == async.StatusCompleted {
		status = done.Metadata["cache_status"]
	}
	return status, string(raw)
}

// A queued job shares the entry in the same way. The provider list counts as it
// is when the job runs, not as it was when the job was submitted.
func TestResponseCacheSharesAModelWithItsOnlyProviderInAQueuedJob(t *testing.T) {
	for _, tc := range []struct {
		name, modelOfB, noted, want string
	}{
		{"one provider", "other", "", "hit_exact"},
		{"two providers", "gpt-5.5", "", "miss"},
		{"one provider at the submit, two at the run", "gpt-5.5", "1", "miss"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := queuedJobCacheServer(t, func(cfg *config.Config) {
				b := cfg.Providers["b"]
				b.Models = []string{tc.modelOfB}
				cfg.Providers["b"] = b
			})
			const body = `{"model":"gpt-5.5","messages":[{"role":"user","content":"hello"}]}`
			if status, answer := cacheAsk(t, srv, "/v1/chat/completions", body); status != "miss" {
				t.Fatalf("setup: %q %s, want miss", status, answer)
			}
			metadata := map[string]string{"org_id": "org-cache", "key_org_id": "org-cache", "key_type": "internal"}
			if tc.noted != "" {
				metadata["cache_only_provider"] = tc.noted
			}
			if status, answer := cacheJob(t, srv, "a/gpt-5.5", body, metadata); status != tc.want || !strings.Contains(answer, "from-a") {
				t.Errorf("job for a/gpt-5.5 after gpt-5.5: %q %s, want %s from-a", status, answer, tc.want)
			}
		})
	}
}

// The same when one of the two is a connected account of the organization.
func TestResponseCacheKeepsAConnectedAccountApart(t *testing.T) {
	const model = "llama-3.3-70b"
	srv, _ := twoProviderCacheServer(t, func(cfg *config.Config) {
		cfg.OrgProviders.AllowPrivateURLs = true
		cfg.Auth.Keys[0].KeyType = "byok"
		cfg.Providers["groq"] = cfg.Providers["a"]
	})
	org := *srv.handlers.tenantStore.Get("org-cache")
	org.Providers = map[string]*tenant.ProviderConfig{"b": {Enabled: true, APIKey: "org-b", Models: []string{model}}}
	srv.handlers.tenantStore.Set("org-cache", &org)
	if _, err := srv.accountPoolMgr.CreateAccount(accountpool.Caller{WorkspaceID: "org-cache", UserID: "admin", IsAdmin: true}, accountpool.CreateAccountRequest{
		Provider: "groq", Label: "groq", AuthType: accountpool.AuthTypeOAuth2, Scope: accountpool.ScopeWorkspacePool,
		OAuthAccessToken: "pool-groq", Models: []string{model},
	}); err != nil {
		t.Fatal(err)
	}
	for i, step := range []struct{ provider, prompt, cache, answer string }{
		{"groq", "hello", "miss", "from-a"}, {"b", "hello.", "miss", "from-b"},
		{"b", "hello", "hit_semantic", "from-b"}, {"groq", "hello", "hit_exact", "from-a"},
	} {
		body := `{"model":"` + step.provider + `/` + model + `","messages":[{"role":"user","content":"` + step.prompt + `"}]}`
		if status, answer := cacheAsk(t, srv, "/v1/chat/completions", body); status != step.cache || !strings.Contains(answer, step.answer) {
			t.Errorf("request %d %+v: %q %s", i+1, step, status, answer)
		}
	}
}

// The platform sends a provider key with a request and can name its provider in
// a header, with a bare model name.
func TestResponseCacheKeepsTheProviderOfASentKeyApart(t *testing.T) {
	srv, _ := twoProviderCacheServer(t, func(cfg *config.Config) {
		cfg.OrgProviders.AllowPrivateURLs = true
		cfg.Auth.Keys[0].KeyType = "byok"
		cfg.Auth.Keys[0].Metadata["auth_platform_byok"] = "true"
	})
	for i, step := range []struct{ provider, cache string }{{"a", "miss"}, {"b", "miss"}, {"a", "hit_exact"}, {"b", "hit_exact"}} {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"gpt-5.5","messages":[{"role":"user","content":"hello"}]}`))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer sk-agentcc-cached")
		req.Header.Set(models.ProviderKeyHeader, "sent-key")
		req.Header.Set(platformProviderHintHeader, step.provider)
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		if got := w.Header().Get("x-agentcc-cache"); got != step.cache || !strings.Contains(w.Body.String(), "from-"+step.provider) {
			t.Errorf("request %d %+v: %d %q %s", i+1, step, w.Code, got, w.Body)
		}
	}
}

// An alias of an access group and the model that it stands for are one request.
func TestResponseCacheSharesAnAliasWithItsModel(t *testing.T) {
	srv, calls := twoProviderCacheServer(t, func(cfg *config.Config) {
		cfg.Auth.Keys[0].Metadata["access_groups"] = "team"
		cfg.Routing.AccessGroups = config.AccessGroupsConfig{"team": {Models: []string{"gpt-5.5"}, Aliases: map[string]string{"fast": "gpt-5.5"}}}
	})
	for i, model := range []string{"fast", "gpt-5.5", "fast"} {
		status, _ := cacheAsk(t, srv, "/v1/chat/completions", `{"model":"`+model+`","messages":[{"role":"user","content":"hello"}]}`)
		if want := []string{"miss", "hit_exact", "hit_exact"}[i]; status != want {
			t.Errorf("%s: %q, want %s", model, status, want)
		}
	}
	if got := calls.Load(); got != 1 {
		t.Errorf("%d provider calls, want 1", got)
	}
}

// Load balancing between two providers is not the caller's choice: the answer
// of either one is served to the next identical request.
func TestResponseCacheHitsAcrossBalancedProviders(t *testing.T) {
	srv, calls := twoProviderCacheServer(t, func(cfg *config.Config) {
		cfg.Routing.DefaultStrategy = "round-robin"
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"gpt-5.5": {{Provider: "a", Weight: 1}, {Provider: "b", Weight: 1}}}
	})
	ask := func(prompt string) (string, string) {
		return cacheAsk(t, srv, "/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"`+prompt+`"}]}`)
	}
	prompts := []string{"one", "two", "three"} // an odd number, so a repeat is the other provider's turn
	answers := map[string]string{}
	for _, prompt := range prompts {
		_, answers[prompt] = ask(prompt)
	}
	if answers["one"] == answers["two"] {
		t.Fatalf("setup: one provider answered both: %s", answers["one"])
	}
	for _, prompt := range prompts {
		if status, got := ask(prompt); status != "hit_exact" || got != answers[prompt] {
			t.Errorf("%s again: %q %s, want hit_exact %s", prompt, status, got, answers[prompt])
		}
	}
	if calls.Load() != 3 {
		t.Errorf("%d provider calls, want 3", calls.Load())
	}
}

// A provider lock is a header or a metadata entry, and a conditional route can
// match on metadata, user or session. None of them is in the key by itself, but
// each request gets the answer of the provider that the lock or the route names.
func TestResponseCacheKeepsLocksAndRulesApart(t *testing.T) {
	srv, _ := twoProviderCacheServer(t, func(cfg *config.Config) {
		cfg.ModelMap = map[string]string{"gpt-5.5": "a"}
		cfg.Routing.ProviderLock = config.ProviderLockConfig{Enabled: true}
		for _, rule := range [][3]string{{"metadata.tier", "a", "a"}, {"metadata.tier", "b", "b"}, {"user", "b", "b"}, {"session_id", "b", "b"}} {
			cfg.Routing.ConditionalRoutes = append(cfg.Routing.ConditionalRoutes, config.ConditionalRouteConfig{
				Name: strings.Join(rule[:], "-"), Condition: config.ConditionConfig{Field: rule[0], Op: "$eq", Value: rule[1]},
				Action: config.RouteActionConfig{Provider: rule[2]},
			})
		}
	})
	const lock, metadata, session = "x-agentcc-provider-lock", "x-agentcc-metadata", "x-agentcc-session-id"
	for i, step := range []struct{ prompt, header, value, fields, cache, answer string }{
		{"hello", lock, "a", "", "miss", "from-a"},
		{"hello.", lock, "b", "", "miss", "from-b"},
		{"hello", lock, "b", "", "hit_semantic", "from-b"},
		{"hello", "", "", "", "miss", "from-a"},
		{"hello", lock, "a", "", "hit_exact", "from-a"},
		{"hello", "", "", `"metadata":{"provider_lock":"a"}`, "hit_exact", "from-a"},
		{"hello", "", "", `"metadata":{"provider_lock":"b"}`, "hit_semantic", "from-b"},
		{"hello", "", "", `"metadata":{"tier":"a"}`, "miss", "from-a"},
		{"hello", "", "", `"metadata":{"tier":"b"}`, "miss", "from-b"},
		{"hello.", "", "", `"metadata":{"tier":"a"}`, "hit_semantic", "from-a"},
		{"hello", "", "", `"metadata":{"tier":"b","request":"2"}`, "hit_exact", "from-b"},
		{"hello", metadata, `{"tier":"b"}`, "", "hit_exact", "from-b"},
		{"hello", "", "", `"user":"b"`, "hit_exact", "from-b"},
		{"hello", session, "b", "", "hit_exact", "from-b"},
		{"hello", session, "other", `"user":"other"`, "hit_exact", "from-a"},
	} {
		fields := ""
		if step.fields != "" {
			fields = "," + step.fields
		}
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"gpt-5.5","messages":[{"role":"user","content":"`+step.prompt+`"}]`+fields+`}`))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer sk-agentcc-cached")
		if step.header != "" {
			req.Header.Set(step.header, step.value)
		}
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		if got := w.Header().Get("x-agentcc-cache"); w.Code != http.StatusOK || got != step.cache || !strings.Contains(w.Body.String(), step.answer) {
			t.Errorf("request %d %+v: %d %q %s", i+1, step, w.Code, got, w.Body)
		}
	}
}

// A queued job that is kept in Redis has its lock only in the metadata it was
// stored with. It still gets the answer of the locked provider, and so does a
// job that names its provider in the model.
func TestResponseCacheKeepsTheLockOfAQueuedJob(t *testing.T) {
	srv := queuedJobCacheServer(t, func(cfg *config.Config) {
		cfg.ModelMap = map[string]string{"gpt-5.5": "a"}
		cfg.Routing.ProviderLock = config.ProviderLockConfig{Enabled: true}
	})
	const body = `{"model":"gpt-5.5","messages":[{"role":"user","content":"hello"}]}`
	if status, answer := cacheAsk(t, srv, "/v1/chat/completions", body); status != "miss" || !strings.Contains(answer, "from-a") {
		t.Fatalf("setup: %q %s, want a miss answered by a", status, answer)
	}
	for _, tc := range []struct{ model, lock, cache, answer string }{
		{"gpt-5.5", "b", "miss", "from-b"}, {"gpt-5.5", "b", "hit_exact", "from-b"}, {"gpt-5.5", "", "hit_exact", "from-a"},
		{"b/gpt-5.5", "", "miss", "from-b"}, {"b/gpt-5.5", "", "hit_exact", "from-b"},
	} {
		metadata := map[string]string{"org_id": "org-cache", "key_org_id": "org-cache", "key_type": "internal"}
		if tc.lock != "" {
			metadata["provider_locked"], metadata["provider_lock_target"] = "true", tc.lock
		}
		if status, answer := cacheJob(t, srv, tc.model, body, metadata); status != tc.cache || !strings.Contains(answer, tc.answer) {
			t.Errorf("job %+v: %s", tc, answer)
		}
	}
	// The request itself, with the same lock, makes the same key as its job.
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer sk-agentcc-cached")
	req.Header.Set("x-agentcc-provider-lock", "b")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if got := w.Header().Get("x-agentcc-cache"); got != "hit_exact" || !strings.Contains(w.Body.String(), "from-b") {
		t.Errorf("request with lock b: %q %s, want hit_exact from-b", got, w.Body)
	}
}

// limitUpstream answers with the output limit it was sent, and ends each answer
// with finish.
func limitUpstream(finish string) *httptest.Server {
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var sent struct {
			MaxTokens           int `json:"max_tokens"`
			MaxCompletionTokens int `json:"max_completion_tokens"`
		}
		_ = json.NewDecoder(r.Body).Decode(&sent)
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"max_tokens=%d"},"finish_reason":%q}]}`, max(sent.MaxTokens, sent.MaxCompletionTokens), finish)
	}))
}

// An answer that a cost cap cut is not stored: the same request without the cap
// would get it. A complete answer is stored, and a cap that the call fits under
// changes nothing.
func TestResponseCacheLeavesOutCallsWithALoweredLimit(t *testing.T) {
	noLimit := strings.Replace(r7BudgetBody, `"max_tokens":2000,`, "", 1)
	newName := strings.Replace(r7BudgetBody, "max_tokens", "max_completion_tokens", 1)
	for _, tc := range []struct{ name, body, finish, maxCost, clamped, second, answer string }{
		{"lowered, cut", r7BudgetBody, "length", "300", "300", "miss", "max_tokens=2000"},
		{"lowered, complete", r7BudgetBody, "stop", "300", "300", "hit_exact", "max_tokens=300"},
		{"max_completion_tokens lowered, cut", newName, "length", "300", "300", "miss", "max_tokens=2000"},
		{"not lowered, cut", r7BudgetBody, "length", "4000", "", "hit_exact", "max_tokens=2000"},
		{"set on a call without one, cut", noLimit, "length", "3000", "3000", "miss", "max_tokens=0"},
		{"set on a call without one, complete", noLimit, "stop", "3000", "3000", "hit_exact", "max_tokens=3000"},
		{"none on a call without one, cut", noLimit, "length", "8000", "", "hit_exact", "max_tokens=0"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := limitUpstream(tc.finish)
			defer up.Close()
			ht := r7BudgetGateway(t, up.URL, nil)
			h := ht.srv.handlers
			h.tenantStore.Set(r7BudgetOrg, &tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true}})
			plugin := cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute)
			h.engine = pipeline.NewEngine(h.engine.Plugin("auth"), h.engine.Plugin("agentbudget"), plugin)

			limit, _ := strconv.Atoi(tc.maxCost)
			w := r7BudgetChat(t, ht, r7BudgetKey, tc.body, "x-agentcc-max-cost-usd", r7USD(r7Worst(t, ht, limit)))
			if got := w.Header().Get(agentbudget.HeaderMaxTokensClamped); w.Code != http.StatusOK || got != tc.clamped || w.Header().Get("x-agentcc-cache") != "miss" {
				t.Fatalf("with the cap: %d, limit lowered to %q, cache %q: %s", w.Code, got, w.Header().Get("x-agentcc-cache"), w.Body)
			}
			w = r7BudgetChat(t, ht, r7BudgetKey, tc.body)
			if got := w.Header().Get("x-agentcc-cache"); w.Code != http.StatusOK || got != tc.second || !strings.Contains(w.Body.String(), tc.answer) {
				t.Errorf("without the cap: %d %q %s, want %s and %s", w.Code, got, w.Body, tc.second, tc.answer)
			}
		})
	}
}

// On /v1/messages a cost cap lowers max_tokens before the pipeline. The
// gateway's own key then holds the lowered limit, but a caller's own key does not.
func TestResponseCacheLeavesOutMessagesWithALoweredLimit(t *testing.T) {
	for _, tc := range []struct{ name, finish, maxCost, second, answer string }{
		{"lowered, cut", "length", "300", "miss", "max_tokens=2000"},
		{"lowered, complete", "stop", "300", "hit_exact", "max_tokens=300"},
		{"not lowered, cut", "length", "8000", "hit_exact", "max_tokens=2000"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := limitUpstream(tc.finish)
			defer up.Close()
			ht := r7BudgetGateway(t, up.URL, nil)
			h := ht.srv.handlers
			h.tenantStore.Set(r7BudgetOrg, &tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true}})
			h.engine = pipeline.NewEngine(h.engine.Plugin("auth"),
				cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute))
			limit, _ := strconv.Atoi(tc.maxCost)
			w := mccMessages(t, ht.srv, r7BudgetKey, r7BudgetBody, "x-agentcc-cache-key", "k", "x-agentcc-max-cost-usd", r7USD(r7Worst(t, ht, limit)))
			if w.Code != http.StatusOK || w.Header().Get("x-agentcc-cache") != "miss" {
				t.Fatalf("with the cap: %d, cache %q: %s", w.Code, w.Header().Get("x-agentcc-cache"), w.Body)
			}
			w = mccMessages(t, ht.srv, r7BudgetKey, r7BudgetBody, "x-agentcc-cache-key", "k")
			if got := w.Header().Get("x-agentcc-cache"); w.Code != http.StatusOK || got != tc.second || !strings.Contains(w.Body.String(), tc.answer) {
				t.Errorf("without the cap: %d %q %s, want %s and %s", w.Code, got, w.Body, tc.second, tc.answer)
			}
		})
	}
}

// finishAs ends every answer with the given finish reason.
type finishAs string

func (finishAs) Name() string  { return "finish-as" }
func (finishAs) Priority() int { return 601 }
func (finishAs) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (f finishAs) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if rc.Response != nil {
		rc.Response.Choices[0].FinishReason = string(f)
	}
	return pipeline.ResultContinue()
}

// A strict budget sets a limit on a call without one before the pipeline. The
// gateway's own key then holds that limit, but a caller's own key does not.
func TestResponseCacheLeavesOutCallsLimitedByAStrictBudget(t *testing.T) {
	const noLimit = `{"model":"openai/gpt-6-sol","messages":[{"role":"user","content":"hi"}]}`
	for _, tc := range []struct {
		name, ownKey, finish string
		strictAfter          bool // the second call is under the budget too
		second               string
	}{
		{"own key, cut", "k", "length", false, "miss"},
		{"own key, complete", "k", "stop", false, "hit_exact"},
		{"gateway key, cut", "", "length", false, "miss"},
		{"gateway key, cut, same budget", "", "length", true, "hit_exact"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g, _, _ := capComposedGateway(t, finishAs(tc.finish),
				cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute))
			cfg := g.tenants.Get("org-m")
			cfg.Cache = &tenant.CacheConfig{Enabled: true}
			g.tenants.Set("org-m", cfg)
			headers := map[string]string{}
			if tc.ownKey != "" {
				headers["x-agentcc-cache-key"] = tc.ownKey
			}
			for _, want := range []string{"miss", tc.second} {
				w := g.chat(t, noLimit, headers)
				if got := w.Header().Get("x-agentcc-cache"); w.Code != http.StatusOK || got != want {
					t.Fatalf("%d, cache %q, want %q: %s", w.Code, got, want, w.Body)
				}
				cfg.Budgets.AdmissionCapsEnabled = tc.strictAfter
				g.tenants.Set("org-m", cfg)
			}
		})
	}
}

// The org's own limit for a model is set on a call without one after the key was
// made, as a cost cap is. Only a cut answer is left out: else such an org would
// get no hits at all from calls without a limit.
func TestResponseCacheKeepsCompleteAnswersUnderTheOrgModelLimit(t *testing.T) {
	for finish, second := range map[string]string{"stop": "hit_exact", "length": "miss"} {
		t.Run(finish, func(t *testing.T) {
			up := limitUpstream(finish)
			defer up.Close()
			ht := r7BudgetGateway(t, up.URL, nil)
			h, limit := ht.srv.handlers, 500
			h.tenantStore.Set(r7BudgetOrg, &tenant.OrgConfig{
				Cache: &tenant.CacheConfig{Enabled: true},
				ModelDatabase: &tenant.ModelDatabaseOrgConfig{Overrides: map[string]*tenant.ModelOverrideOrgConfig{
					"gpt-4o": {MaxOutputTokens: &limit},
				}},
			})
			validate := validation.New(true, testModelDBPtr().Load)
			validate.SetTenantStore(h.tenantStore)
			h.engine = pipeline.NewEngine(h.engine.Plugin("auth"), validate,
				cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute))
			for _, want := range []string{"miss", second} {
				w := r7BudgetChat(t, ht, r7BudgetKey, `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`)
				if got := w.Header().Get("x-agentcc-cache"); got != want || !strings.Contains(w.Body.String(), "max_tokens=500") {
					t.Errorf("%d %q %s, want %s and max_tokens=500", w.Code, got, w.Body, want)
				}
			}
		})
	}
}

// plugins, transforms and route reach OpenRouter on the organization's own key,
// so a request with one of them is not answered by a request without it.
func TestResponseCacheKeepsOpenRouterFieldsApart(t *testing.T) {
	for _, field := range []string{`"plugins":[{"id":"web"}]`, `"transforms":["middle-out"]`, `"route":"fallback"`} {
		t.Run(field, func(t *testing.T) {
			org := byokOrg()
			org.Cache = &tenant.CacheConfig{Enabled: true}
			g := newRoutingGateway(t, org)
			h := g.srv.handlers
			plugin := cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute)
			h.engine = pipeline.NewEngine(plugin, h.engine.Plugin("cost"), h.engine.Plugin("credits"))
			for i, step := range []struct{ fields, cache string }{{"", "miss"}, {field, "miss"}, {field, "hit_exact"}, {"", "hit_exact"}} {
				w := g.chat(t, body(managedModel, step.fields))
				if got := w.Header().Get("x-agentcc-cache"); w.Code != http.StatusOK || got != step.cache {
					t.Errorf("request %d (%s): %d %q, want 200 %s: %s", i+1, step.fields, w.Code, got, step.cache, w.Body)
				}
			}
			name, _, _ := strings.Cut(strings.TrimPrefix(field, `"`), `"`)
			if len(g.openrouter.received()) != 2 || lastBody(t, g.openrouter)[name] == nil {
				t.Errorf("OpenRouter got %v, want two calls and %s in the second", g.openrouter.received(), name)
			}
		})
	}
}

// Requests that ask the same on two endpoints can share an entry. The answer
// still has the shape of the endpoint that asked.
func TestResponseCacheHitKeepsTheShapeOfTheEndpoint(t *testing.T) {
	endpoints := []struct{ path, body string }{
		{"/v1/chat/completions", `{"model":"gpt-5.5","max_tokens":16,"messages":[{"role":"user","content":"hello"}]}`},
		{"/v1/messages", `{"model":"gpt-5.5","max_tokens":16,"messages":[{"role":"user","content":"hello"}]}`},
		{"/v1beta/models/gpt-5.5:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hello"}]}],"generationConfig":{"maxOutputTokens":16}}`},
	}
	shape := func(body string) string {
		var fields map[string]any
		if err := json.Unmarshal([]byte(body), &fields); err != nil {
			t.Fatalf("%v: %s", err, body)
		}
		return strings.Join(slices.Sorted(maps.Keys(fields)), " ")
	}
	for i, first := range endpoints {
		up := httptest.NewServer(&dialectUpstream{reply: "stored"})
		defer up.Close()
		srv := cacheTestServer(t, up, cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute), 0)
		cacheAsk(t, srv, first.path, first.body)
		for j, second := range endpoints {
			fresh := cacheTestServer(t, up, cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute), 0)
			_, want := cacheAsk(t, fresh, second.path, second.body)
			status, got := cacheAsk(t, srv, second.path, second.body)
			if i == j && status != "hit_exact" {
				t.Errorf("%s twice: %q, want hit_exact", first.path, status)
			}
			if i == 0 && j == 1 && status != "hit_exact" {
				t.Errorf("%s after %s: %q, want hit_exact", second.path, first.path, status)
			}
			if shape(got) != shape(want) || !strings.Contains(got, "stored") {
				t.Errorf("%s after %s (%s): %s, want the shape of %s", second.path, first.path, status, got, want)
			}
		}
	}
}
