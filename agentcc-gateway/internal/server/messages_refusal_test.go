package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// refusedMessages answers every request with status, body and a Retry-After of 7 seconds.
func refusedMessages(t *testing.T, status int, body string) *messagesHost {
	t.Helper()
	h := startMessagesHost(t, func(string, int, bool) (int, string) { return status, body })
	next := h.Config.Handler
	h.Config.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			w.Header().Set("Retry-After", "7")
		}
		next.ServeHTTP(w, r)
	})
	return h
}

// A provider's refusal of a request that goes out as written reads the same for the
// caller, streamed or not, and whether or not its organization has a chain: the
// provider's status and text, the code made from the status, and how long to wait.
func TestAProvidersRefusalReadsTheSameInEveryForm(t *testing.T) {
	typed := func(kind, message string) string {
		return `{"type":"error","error":{"type":"` + kind + `","message":"` + message + `"}}`
	}
	for _, tt := range []struct {
		status           int
		body, code, text string
	}{
		{http.StatusBadRequest, typed("invalid_request_error", "synthetic: too long"), "provider_400", "synthetic: too long"},
		{http.StatusUnauthorized, typed("authentication_error", "synthetic: who"), codeProviderAuthFailed, ""},
		{http.StatusPaymentRequired, typed("billing_error", "synthetic: pay"), "provider_402", "synthetic: pay"},
		{http.StatusNotFound, typed("not_found_error", "synthetic: no model"), "provider_404", "synthetic: no model"},
		{http.StatusRequestTimeout, typed("timeout_error", "synthetic: slow"), "provider_408", "synthetic: slow"},
		{http.StatusConflict, typed("conflict_error", "synthetic: busy"), "provider_409", "synthetic: busy"},
		{http.StatusRequestEntityTooLarge, typed("request_too_large", "synthetic: large"), "provider_413", "synthetic: large"},
		{http.StatusUnprocessableEntity, `{"error":{"message":"synthetic: a router's form","code":"bad_shape"}}`, "provider_422", "synthetic: a router's form"},
		{http.StatusTooManyRequests, typed("rate_limit_error", "synthetic: wait"), "provider_429", "synthetic: wait"},
		{http.StatusInternalServerError, typed("api_error", "synthetic: broken"), "provider_500", "synthetic: broken"},
		{http.StatusServiceUnavailable, `<html>synthetic: down</html>`, "provider_503", "synthetic: down"},
		{529, chainOverloaded, "provider_529", "synthetic overload"},
		// The organization's own key, of a shape that no pattern knows.
		{http.StatusInternalServerError, typed("api_error", "synthetic: org-alpha-key is broken"), "provider_500", upstreamErrorWithheld},
	} {
		t.Run(fmt.Sprintf("%d/%s", tt.status, tt.text), func(t *testing.T) {
			var first string
			for _, routing := range []string{``, `"strategy":"round_robin"`} {
				for _, stream := range []bool{false, true} {
					form := fmt.Sprintf("chain=%v/stream=%v", routing != "", stream)
					host := refusedMessages(t, tt.status, tt.body)
					w := chainCall(chainGateway(t, host, host, r7StartUpstream(t, nil), routing), fmt.Sprintf(claudeCodeBody, "org-model", stream))
					var got struct {
						Type  string `json:"type"`
						Error struct {
							Type, Code, Message string
						} `json:"error"`
					}
					if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
						t.Fatalf("%s: %v\n%s", form, err, w.Body)
					}
					want := tt.status
					if tt.code == codeProviderAuthFailed {
						want = http.StatusBadGateway // the caller's own key is not the refused one
					}
					if w.Code != want || got.Type != "error" || got.Error.Code != tt.code || !strings.Contains(got.Error.Message, tt.text) {
						t.Errorf("%s: %d %s, want %d with the code %s and the text %q", form, w.Code, w.Body, want, tt.code, tt.text)
					}
					if strings.Contains(w.Body.String(), "org-alpha-key") {
						t.Errorf("%s: the answer quotes the key: %s", form, w.Body)
					}
					wait := "7"
					if tt.code == codeProviderAuthFailed {
						wait = "" // waiting does not cure a key
					}
					if after := w.Header().Get("Retry-After"); after != wait {
						t.Errorf("%s: Retry-After = %q, want %q", form, after, wait)
					}
					if read := fmt.Sprintf("%s %s %s", got.Error.Type, got.Error.Code, got.Error.Message); first == "" {
						first = read
					} else if read != first {
						t.Errorf("%s reads\n%s\nthe first form\n%s", form, read, first)
					}
				}
			}
		})
	}
}

// Retries and failover judge a refusal by the provider's own status, streamed or not:
// a 502 on the list means a provider that is broken, not a request it refuses, and a
// provider's timeout is one.
func TestAProvidersRefusalIsJudgedTheSameInEveryForm(t *testing.T) {
	const retry502 = `"retry":{"enabled":true,"max_retries":1,"initial_delay":"1ms","max_delay":"2ms","multiplier":1,"on_status_codes":[502]}`
	const onTimeout = `"failover":{"enabled":true,"max_attempts":2,"on_status_codes":[503],"on_timeout":true}`
	for _, tt := range []struct {
		name, routing string
		status        int
		alpha, beta   int // how often each is asked
	}{
		{"402 is no bad gateway", retry502, http.StatusPaymentRequired, 1, 0},
		{"408 is no bad gateway", retry502, http.StatusRequestTimeout, 1, 0},
		{"409 is no bad gateway", retry502, http.StatusConflict, 1, 0},
		{"413 is no bad gateway", retry502, http.StatusRequestEntityTooLarge, 1, 0},
		{"422 is no bad gateway", retry502, http.StatusUnprocessableEntity, 1, 0},
		{"500 is one", retry502, http.StatusInternalServerError, 2, 0},
		{"a redirect is one", retry502, http.StatusFound, 2, 0},
		{"408 is a timeout", onTimeout, http.StatusRequestTimeout, 1, 1},
		{"504 is a timeout", onTimeout, http.StatusGatewayTimeout, 1, 1},
		{"413 is none", onTimeout, http.StatusRequestEntityTooLarge, 1, 0},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%v", tt.name, stream), func(t *testing.T) {
				alpha := startMessagesHost(t, func(string, int, bool) (int, string) {
					return tt.status, `{"type":"error","error":{"type":"some_error","message":"synthetic refusal"}}`
				})
				beta := startMessagesHost(t, func(model string, _ int, stream bool) (int, string) {
					return http.StatusOK, chainAnswer(model, stream)
				})
				w := chainCall(chainGateway(t, alpha, beta, r7StartUpstream(t, nil), tt.routing), fmt.Sprintf(claudeCodeBody, "org-model", stream))
				_, toAlpha, _, _ := alpha.calls()
				_, toBeta, _, _ := beta.calls()
				if len(toAlpha) != tt.alpha || len(toBeta) != tt.beta {
					t.Errorf("alpha was asked %d times and beta %d, want %d and %d: %d %s", len(toAlpha), len(toBeta), tt.alpha, tt.beta, w.Code, w.Body)
				}
				want := tt.status
				if tt.beta > 0 {
					want = http.StatusOK
				} else if tt.status < http.StatusBadRequest {
					want = http.StatusBadGateway
				}
				if w.Code != want {
					t.Errorf("status = %d, want %d", w.Code, want)
				}
			})
		}
	}
}

// A refused token count tells how long to wait too.
func TestARefusedTokenCountTellsHowLongToWait(t *testing.T) {
	host := refusedMessages(t, http.StatusTooManyRequests, `{"type":"error","error":{"type":"rate_limit_error","message":"synthetic: wait"}}`)
	srv := chainGateway(t, host, host, r7StartUpstream(t, nil), "")
	req := httptest.NewRequest(http.MethodPost, "/v1/messages/count_tokens", strings.NewReader(`{"model":"org-model","messages":[{"role":"user","content":"hello"}]}`))
	req.Header.Set("x-api-key", r7CustA)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusTooManyRequests || w.Header().Get("Retry-After") != "7" {
		t.Errorf("-> %d, Retry-After %q: %s", w.Code, w.Header().Get("Retry-After"), w.Body)
	}
}

// A connected account that its provider refuses with a 429 rests as long as the provider
// asks: until then the gateway answers without calling it again.
func TestAConnectedAccountRestsAsLongAsItsProviderAsks(t *testing.T) {
	const model = "claude-sonnet-4-5"
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			g := newRestingGateway(t, &tenant.OrgConfig{})
			up := &nativeLimits{code: "rate_limit_exceeded"} // asks for 120 seconds
			upstream := httptest.NewServer(up)
			t.Cleanup(upstream.Close)
			cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{"anthropic": {BaseURL: upstream.URL, APIFormat: "anthropic"}}, false)
			t.Cleanup(cache.EvictAll)
			g.srv.handlers.orgProviderCache = cache
			g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
				r.Provider, r.OAuthAccessToken, r.Models = "anthropic", "oa-one", []string{model}
			})
			key := g.key(t, "alice", nil, nil)
			body := fmt.Sprintf(`{"model":%q,"max_tokens":16,"stream":%v,"messages":[{"role":"user","content":"hi"}]}`, model, stream)
			for _, call := range []string{"refused by the provider", "refused because the account rests"} {
				t.Log(call)
				g.wantResting(t, g.post(key, "/v1/messages", body), 100, 120)
			}
			if len(up.calls) != 1 {
				t.Errorf("the provider was called %d times, want once", len(up.calls))
			}
		})
	}
}
