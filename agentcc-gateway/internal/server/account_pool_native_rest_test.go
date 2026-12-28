package server

import (
	"cmp"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// nativeLimits answers the token oa-one with a 429 of code, and any other token
// as the provider of the path does.
type nativeLimits struct {
	code  string
	wait  string // the seconds that it asks for, 120 without one
	mu    sync.Mutex
	calls []string // tokens, in order
}

func (n *nativeLimits) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	w.Header().Set("Content-Type", "application/json")
	if r.Method != http.MethodPost {
		_, _ = io.WriteString(w, `{"object":"list","data":[]}`)
		return
	}
	token := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
	n.mu.Lock()
	n.calls = append(n.calls, token)
	n.mu.Unlock()
	stream := strings.Contains(string(body), `"stream":true`) || strings.Contains(r.URL.Path, "streamGenerateContent")
	if token == "oa-one" {
		w.Header().Set("Retry-After", cmp.Or(n.wait, "120"))
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = io.WriteString(w, `{"type":"error","error":{"type":"rate_limit_error","code":"`+n.code+`","message":"refused"}}`)
		return
	}
	if stream {
		w.Header().Set("Content-Type", "text/event-stream")
	}
	const gemini = `{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":1,"candidatesTokenCount":1,"totalTokenCount":2}}`
	switch path := r.URL.Path; {
	case strings.HasSuffix(path, ":countTokens"):
		_, _ = io.WriteString(w, `{"totalTokens":1}`)
	case strings.Contains(path, "enerateContent") && stream:
		_, _ = io.WriteString(w, "data: "+gemini+"\n\n")
	case strings.Contains(path, "enerateContent"):
		_, _ = io.WriteString(w, gemini)
	case strings.HasSuffix(path, "/messages") && stream:
		_, _ = io.WriteString(w, `event: message_start
data: {"type":"message_start","message":{"id":"m","type":"message","role":"assistant","model":"m","content":[],"usage":{"input_tokens":1,"output_tokens":1}}}

event: content_block_start
data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}

event: content_block_delta
data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}

event: content_block_stop
data: {"type":"content_block_stop","index":0}

event: message_delta
data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}

event: message_stop
data: {"type":"message_stop"}

`)
	case strings.HasSuffix(path, "/messages"):
		_, _ = io.WriteString(w, `{"id":"m","type":"message","role":"assistant","model":"m","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":1}}`)
	case stream:
		_, _ = io.WriteString(w, `data: {"id":"c","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`+"\n\ndata: [DONE]\n\n")
	default:
		_, _ = io.WriteString(w, `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
	}
}

// A route that passes the provider's own format through, and a translated
// stream that does not open, rest the account and answer as chat does.
func TestNativeRateLimitRestsTheModelAndPointsToTheNextCall(t *testing.T) {
	const (
		messages = `{"model":"MODEL","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`
		contents = `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`
	)
	streamed := strings.Replace(messages, "{", `{"stream":true,`, 1)
	models := map[string]string{"anthropic": "claude-sonnet-4-5", "google": "gemini-2.5-flash", "xai": "grok-4.5"}
	for name, route := range map[string]struct{ provider, path, body string }{
		"messages":                   {"anthropic", "/v1/messages", messages},
		"messages stream":            {"anthropic", "/v1/messages", streamed},
		"messages stream translated": {"xai", "/v1/messages", streamed},
		"gemini":                     {"google", "/v1beta/models/MODEL:generateContent", contents},
		"gemini stream":              {"google", "/v1beta/models/MODEL:streamGenerateContent?alt=sse", contents},
		"gemini count":               {"google", "/v1beta/models/MODEL:countTokens", contents},
	} {
		for _, code := range []string{"rate_limit_exceeded", "insufficient_quota"} {
			t.Run(name+"/"+code, func(t *testing.T) {
				model := models[route.provider]
				path, body := strings.Replace(route.path, "MODEL", model, 1), strings.Replace(route.body, "MODEL", model, 1)
				g := newRestingGateway(t, &tenant.OrgConfig{})
				up := &nativeLimits{code: code}
				upstream := httptest.NewServer(up)
				t.Cleanup(upstream.Close)
				cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
					"anthropic": {BaseURL: upstream.URL, APIFormat: "anthropic"},
					"google":    {BaseURL: upstream.URL, APIFormat: "gemini"},
					"xai":       {BaseURL: upstream.URL, APIFormat: "openai"},
				}, false)
				t.Cleanup(cache.EvictAll)
				g.srv.handlers.orgProviderCache = cache
				strategy := accountpool.StrategyPriorityFallback
				if _, err := g.srv.accountPoolMgr.UpdatePolicy(accountpool.Caller{WorkspaceID: "org-m", UserID: "admin", IsAdmin: true},
					accountpool.UpdatePolicyRequest{Strategy: &strategy}); err != nil {
					t.Fatal(err)
				}
				var ids []string
				for i, token := range []string{"oa-one", "oa-two"} {
					ids = append(ids, g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
						r.Provider, r.OAuthAccessToken, r.Priority, r.Models = route.provider, token, i+1, []string{model}
					}))
				}
				key := g.key(t, "alice", nil, nil)
				g.wantResting(t, g.post(key, path, body), 1, 1)
				quota := g.srv.accountPoolMgr.Quota()
				if !quota.IsResting(ids[0], model) {
					t.Error("the model does not rest")
				}
				if got, want := quota.IsCooling(ids[0]), code == "insufficient_quota"; got != want {
					t.Errorf("the whole account rests = %v, want %v", got, want)
				}
				if w := g.post(key, path, body); w.Code != http.StatusOK {
					t.Errorf("next request = %d, want 200; body=%s", w.Code, w.Body.String())
				}
				if got := strings.Join(up.calls, " "); got != "oa-one oa-two" {
					t.Errorf("the accounts got %q, want one call each", got)
				}
			})
		}
	}
}
