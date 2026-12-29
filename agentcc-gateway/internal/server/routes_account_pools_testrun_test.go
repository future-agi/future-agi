package server

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// fakePoolUpstream answers OpenAI-format chat completions. When reject is set
// it answers 401 with an error body that quotes a key fragment, which must
// never reach the test-run response.
func fakePoolUpstream(t *testing.T, reject *atomic.Bool, gotModel *atomic.Value) *httptest.Server {
	t.Helper()
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/chat/completions") {
			http.NotFound(w, r)
			return
		}
		raw, _ := io.ReadAll(r.Body)
		var body struct {
			Model string `json:"model"`
		}
		_ = json.Unmarshal(raw, &body)
		gotModel.Store(body.Model)
		w.Header().Set("Content-Type", "application/json")
		if reject.Load() {
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"error":{"message":"Incorrect API key provided: sk-leak-fragment-zz","type":"invalid_request_error","code":"invalid_api_key"}}`))
			return
		}
		_, _ = w.Write([]byte(`{"id":"chatcmpl-pool","object":"chat.completion","created":1,"model":"deepseek-chat",` +
			`"choices":[{"index":0,"message":{"role":"assistant","content":"pong from pool"},"finish_reason":"stop"}],` +
			`"usage":{"prompt_tokens":40,"completion_tokens":3,"total_tokens":43,"prompt_tokens_details":{"cached_tokens":32}}}`))
	}))
}

func TestAccountPoolTestRunRoute(t *testing.T) {
	srv := newKeyAuthRouteServer(t)
	var reject atomic.Bool
	var gotModel atomic.Value
	upstream := fakePoolUpstream(t, &reject, &gotModel)
	defer upstream.Close()
	// Org base URLs may never be loopback (SSRF guard), so the fake upstream
	// is the operator's base config for openai and accounts carry no base_url.
	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"deepseek": {BaseURL: upstream.URL, APIFormat: "openai"},
	}, false)
	t.Cleanup(orgCache.EvictAll)
	srv.handlers.orgProviderCache = orgCache

	// Create distinct per-user API keys in the same workspace so Alice and Bob have
	// verified separate identities (ordinary customer keys ignore X-Account-Pool-User-Id).
	_, aliceKey := srv.keyStore.Create("alice-pool-test", "alice", nil, nil, map[string]string{
		"org_id":  "org-pool-test",
		"user_id": "alice",
	})
	_, bobKey := srv.keyStore.Create("bob-pool-test", "bob", nil, nil, map[string]string{
		"org_id":  "org-pool-test",
		"user_id": "bob",
	})
	if aliceKey == "" || bobKey == "" {
		t.Fatalf("failed to create alice/bob test keys")
	}

	do := func(user, method, path, body string) *httptest.ResponseRecorder {
		key := aliceKey
		if user == "bob" {
			key = bobKey
		}
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// GAP-05: unauthenticated test runs are refused with 401.
	if w := serveRouteTest(srv, http.MethodPost, "/v1/account-pools/test", ""); w.Code != http.StatusUnauthorized {
		t.Fatalf("unauth POST /v1/account-pools/test = %d, want 401", w.Code)
	}

	// Validation: model and prompt are required.
	if w := do("alice", http.MethodPost, "/v1/account-pools/test", `{"model":""}`); w.Code != http.StatusBadRequest {
		t.Fatalf("empty model = %d, want 400; body=%s", w.Code, w.Body.String())
	}

	// No connected account serves the model yet.
	w := do("alice", http.MethodPost, "/v1/account-pools/test", `{"model":"deepseek/deepseek-chat","prompt":"ping"}`)
	if w.Code != http.StatusConflict || !strings.Contains(w.Body.String(), "no_eligible_account") {
		t.Fatalf("no accounts = %d, want 409 no_eligible_account; body=%s", w.Code, w.Body.String())
	}

	rawKey := "oa-" + "test-fixture-pool-9f2a"
	create := func(user, label string) string {
		w := do(user, http.MethodPost, "/v1/account-pools", `{"provider":"deepseek","label":"`+label+`","auth_type":"oauth2",`+
			`"scope":"personal","oauth_access_token":"`+rawKey+`","models":["deepseek-chat"]}`)
		if w.Code != http.StatusOK {
			t.Fatalf("create %s = %d; body=%s", label, w.Code, w.Body.String())
		}
		var created struct {
			ID string `json:"id"`
		}
		_ = json.Unmarshal(w.Body.Bytes(), &created)
		if created.ID == "" {
			t.Fatalf("create %s returned no id: %s", label, w.Body.String())
		}
		return created.ID
	}
	aliceID := create("alice", "Alice DeepSeek")
	bobID := create("bob", "Bob Personal DeepSeek")

	// A real completion routed through alice's connected account.
	w = do("alice", http.MethodPost, "/v1/account-pools/test",
		`{"model":"deepseek/deepseek-chat","provider":"deepseek","prompt":"ping","system":"Be brief."}`)
	if w.Code != http.StatusOK {
		t.Fatalf("test run = %d; body=%s", w.Code, w.Body.String())
	}
	if strings.Contains(w.Body.String(), rawKey) {
		t.Fatalf("test run response leaked the account secret")
	}
	var out struct {
		Status        string `json:"status"`
		Reply         string `json:"reply"`
		Model         string `json:"model"`
		Strategy      string `json:"strategy"`
		LatencyMs     int64  `json:"latency_ms"`
		CacheRead     int    `json:"cache_read_tokens"`
		RoutedAccount struct {
			ID             string `json:"id"`
			Label          string `json:"label"`
			KeyFingerprint string `json:"key_fingerprint"`
		} `json:"routed_account"`
		Usage struct {
			TotalTokens int `json:"total_tokens"`
		} `json:"usage"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil {
		t.Fatalf("decode: %v; body=%s", err, w.Body.String())
	}
	if out.Status != "ok" || out.Reply != "pong from pool" || out.RoutedAccount.ID != aliceID ||
		out.CacheRead != 32 || out.Usage.TotalTokens != 43 || out.RoutedAccount.KeyFingerprint != "oa-...9f2a" {
		t.Fatalf("unexpected test-run result: %+v", out)
	}
	if out.Strategy == "" {
		t.Fatalf("strategy missing from result")
	}
	if got, _ := gotModel.Load().(string); got != "deepseek-chat" {
		t.Fatalf("upstream model = %q, want provider prefix stripped", got)
	}

	// Pinning another user's personal account must not reach it.
	w = do("alice", http.MethodPost, "/v1/account-pools/test",
		`{"model":"deepseek/deepseek-chat","account_id":"`+bobID+`","prompt":"ping"}`)
	if w.Code != http.StatusConflict || strings.Contains(w.Body.String(), "Bob Personal") {
		t.Fatalf("pinning a foreign personal account = %d, want 409 with no account details; body=%s", w.Code, w.Body.String())
	}

	// Pinning one's own account routes to it.
	w = do("alice", http.MethodPost, "/v1/account-pools/test",
		`{"model":"deepseek-chat","account_id":"`+aliceID+`","prompt":"ping"}`)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), aliceID) {
		t.Fatalf("pinned own account = %d; body=%s", w.Code, w.Body.String())
	}

	// Anthropic OAuth is accepted at account creation.
	w = do("alice", http.MethodPost, "/v1/account-pools", `{"provider":"anthropic","label":"Alice Claude","auth_type":"oauth2",`+
		`"scope":"personal","oauth_access_token":"`+rawKey+`","models":["claude-sonnet-4-5"]}`)
	if w.Code != http.StatusOK {
		t.Fatalf("create anthropic oauth = %d, want 200; body=%s", w.Code, w.Body.String())
	}

	// A provider the gateway can't set up is reported as such, not as an
	// unreachable provider. (custom OIDC with no base_url has no default endpoint.)
	w = do("alice", http.MethodPost, "/v1/account-pools", `{"provider":"custom","label":"Alice Custom","auth_type":"oauth2",`+
		`"scope":"personal","oauth_access_token":"`+rawKey+`","models":["custom/default"]}`)
	if w.Code != http.StatusOK {
		t.Fatalf("create custom = %d; body=%s", w.Code, w.Body.String())
	}
	w = do("alice", http.MethodPost, "/v1/account-pools/test", `{"model":"custom/default","prompt":"ping"}`)
	if w.Code != http.StatusBadGateway || !strings.Contains(w.Body.String(), "provider_setup_failed") {
		t.Fatalf("unbuildable provider = %d, want 502 provider_setup_failed; body=%s", w.Code, w.Body.String())
	}

	// A provider rejection is reported with a fixed message; the provider's
	// own error text (which can quote key fragments) is never echoed.
	reject.Store(true)
	w = do("alice", http.MethodPost, "/v1/account-pools/test",
		`{"model":"deepseek/deepseek-chat","account_id":"`+aliceID+`","prompt":"ping"}`)
	if w.Code != http.StatusBadGateway {
		t.Fatalf("upstream 401 = %d, want 502; body=%s", w.Code, w.Body.String())
	}
	if strings.Contains(w.Body.String(), "sk-leak") || strings.Contains(w.Body.String(), rawKey) {
		t.Fatalf("upstream error text leaked: %s", w.Body.String())
	}
	if !strings.Contains(w.Body.String(), "upstream_error") || !strings.Contains(w.Body.String(), aliceID) {
		t.Fatalf("upstream error lacks code or routed account: %s", w.Body.String())
	}

	// Only the account that the provider refused needs a new sign-in.
	alice := accountpool.Caller{WorkspaceID: "org-pool-test", UserID: "alice"}
	wantPoolAccountReauth(t, srv, alice, aliceID, true)
	bob := accountpool.Caller{WorkspaceID: "org-pool-test", UserID: "bob"}
	wantPoolAccountReauth(t, srv, bob, bobID, false)
}

// wantPoolAccountReauth checks whether the stored account needs a new sign-in.
func wantPoolAccountReauth(t *testing.T, srv *Server, caller accountpool.Caller, id string, want bool) {
	t.Helper()
	view, err := srv.accountPoolMgr.GetAccount(caller, id)
	if err != nil {
		t.Fatalf("GetAccount(%s): %v", id, err)
	}
	if view.ReauthRequired != want || (view.Status == accountpool.StatusReauthRequired) != want {
		t.Fatalf("account %s: status = %q, reauth_required = %v, want reauth_required = %v", id, view.Status, view.ReauthRequired, want)
	}
}

// A test run that the provider refuses with a 401 marks the account as in need
// of a new sign-in. Any other failure leaves that mark unset.
func TestAccountPoolTestMarksReauthOnlyOnUnauthorized(t *testing.T) {
	for _, tc := range []struct {
		status  int
		errType string
		want    bool
	}{
		{http.StatusUnauthorized, "authentication_error", true},
		{http.StatusBadRequest, "invalid_request_error", false},
		{http.StatusForbidden, "permission_error", false},
		{http.StatusTooManyRequests, "rate_limit_error", false},
		{http.StatusInternalServerError, "api_error", false},
	} {
		t.Run(http.StatusText(tc.status), func(t *testing.T) {
			p := newPoolProbe(t, providerError(tc.status, tc.errType, ""))
			caller := accountpool.Caller{WorkspaceID: "org-probe", UserID: "bob"}
			wantPoolAccountReauth(t, p.srv, caller, p.accountID, false)

			// run fails the test unless the answer is a 502 upstream_error.
			out := p.run(t, "claude-haiku-5-5")
			if out.UpstreamStatus != tc.status {
				t.Fatalf("upstream_status = %d, want %d; body=%s", out.UpstreamStatus, tc.status, out.raw)
			}
			wantPoolAccountReauth(t, p.srv, caller, p.accountID, tc.want)
		})
	}
}
