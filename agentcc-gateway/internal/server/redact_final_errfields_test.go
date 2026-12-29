package server

// A provider's error answer names its failure with an error type and code,
// and the gateway hands both to the client: as error.type and error.code, and
// as metadata.provider_type and metadata.provider_code (the Anthropic dialect
// carries the code and metadata too, the GenAI dialect the code as an
// ErrorInfo reason). A URL credential an upstream put in that type or code
// must not reach the client. Every other byte (status, headers, the error's
// message, the provider attribution) stays as it is, and an ordinary type or
// code (invalid_request_error, rate_limit_exceeded, a numeric code, a URL
// with no credential) is relayed exactly as it was.

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	efOrg = "org-ef"
	efKey = "sk-ef-test"
)

// efUpstreamError is the upstream's error body with errType and code, laid
// out as OpenAI writes it ('&' not HTML-escaped).
func efUpstreamError(t *testing.T, errType, code string) string {
	t.Helper()
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(map[string]any{"error": map[string]any{
		"message": "the request was rejected", "type": errType, "code": code, "param": nil,
	}}); err != nil {
		t.Fatal(err)
	}
	return buf.String()
}

// efGateway is the whole gateway in front of an OpenAI upstream that answers
// every call with HTTP 400 and the body script holds.
func efGateway(t *testing.T, script *atomic.Pointer[string]) *Server {
	t.Helper()
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "application/json")
		s := script.Load()
		if s == nil || r.Method != http.MethodPost {
			io.WriteString(w, `{"object":"list","data":[]}`)
			return
		}
		w.WriteHeader(http.StatusBadRequest)
		io.WriteString(w, *s)
	}))
	t.Cleanup(up.Close)
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "ef", Key: efKey, Owner: "t", KeyType: "byok",
		Metadata: map[string]string{"org_id": efOrg},
	}}
	off := false
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: up.URL, APIKey: "config-file-key", APIFormat: "openai",
		Models: []string{"gpt-4o"}, AutoDiscover: &off,
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	tenants := tenant.NewStore()
	tenants.Set(efOrg, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai": {APIKey: "org-key", Enabled: true, Models: []string{"gpt-4o"}},
	}})
	ks := auth.NewKeyStore(cfg.Auth)
	engine := pipeline.NewEngine(authplugin.New(ks, true))
	srv := New(cfg, "", registry, engine, ks, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv
}

// efCredentialURLs are the synthetic credential forms an upstream's error
// type or code carries.
var efCredentialURLs = []struct{ name, url string }{
	{"key", "https://provider.invalid/v1beta/models/m:generateContent?alt=sse&key=SYNTHEFKEY0001"},
	{"sig", "https://provider.invalid/blob/c?sv=2024-11-04&sig=SYNTHEFSIG0002"},
	{"api_key", "https://provider.invalid/v1/chat?api_key=SYNTHEFAPIKEY0003"},
	{"access_token", "https://provider.invalid/v1/files?access_token=SYNTHEFACCESS0004"},
	{"user_pass", "https://svc-account:SYNTHEFPASS0005@provider.invalid/v1/chat"},
	{"user_only", "https://SYNTHEFUSERTOKEN0006@provider.invalid/v1/chat"},
	{"bad_percent_escape", "https://provider.invalid/v1/x?key=SYNTHEFBADESC0007&q=%zz"},
}

// efCase is one upstream error type and code.
type efCase struct {
	name, errType, code string
	secret              bool
}

func efCases() []efCase {
	var cases []efCase
	for _, c := range efCredentialURLs {
		cases = append(cases,
			efCase{"type/" + c.name, "invalid_request_error (see " + c.url + ")", "invalid_value", true},
			efCase{"code/" + c.name, "invalid_request_error", c.url, true},
			efCase{"both/" + c.name, c.url, "rejected: " + c.url, true},
		)
	}
	return append(cases,
		efCase{"control/enumerated", "invalid_request_error", "rate_limit_exceeded", false},
		efCase{"control/numeric_code", "invalid_request_error", "400", false},
		efCase{"control/url_without_credential", "see https://provider.invalid/docs/errors?lang=en", "https://provider.invalid/v1/chat", false},
	)
}

// efRoutes are the routes a chat model's error answer reaches the client on,
// each in its own dialect.
var efRoutes = []struct{ name, path, body string }{
	{"chat_completions", "/v1/chat/completions", `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`},
	{"messages", "/v1/messages", `{"model":"gpt-4o","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`},
	{"genai", "/v1beta/models/gpt-4o:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`},
}

// efAnswer is the client's answer to one call.
type efAnswer struct {
	status  int
	headers map[string]string
	body    string
}

func efCall(t *testing.T, srv *Server, script *atomic.Pointer[string], upstream, path, body string) efAnswer {
	t.Helper()
	script.Store(&upstream)
	w := objCall(t, srv, http.MethodPost, path, efKey, body, nil)
	headers := map[string]string{}
	for _, h := range []string{"Content-Type", "Retry-After", "WWW-Authenticate", "x-agentcc-upstream-status", "x-should-retry"} {
		headers[h] = w.Header().Get(h)
	}
	return efAnswer{status: w.Code, headers: headers, body: w.Body.String()}
}

func TestRedactFinalErrFieldsUpstreamTypeAndCode(t *testing.T) {
	var script atomic.Pointer[string]
	srv := efGateway(t, &script)

	for _, route := range efRoutes {
		for _, tc := range efCases() {
			t.Run(route.name+"/"+tc.name, func(t *testing.T) {
				redType, redCode := models.RedactCredentials(tc.errType), models.RedactCredentials(tc.code)
				if !tc.secret && (redType != tc.errType || redCode != tc.code) {
					t.Fatalf("control (%q, %q) is changed by the rule set itself", tc.errType, tc.code)
				}
				if models.RedactCredentials(redType) != redType || models.RedactCredentials(redCode) != redCode {
					t.Fatalf("the rule set is not idempotent on (%q, %q)", redType, redCode)
				}

				got := efCall(t, srv, &script, efUpstreamError(t, tc.errType, tc.code), route.path, route.body)
				// What the client must get: the answer to the same upstream
				// error with only its credentials removed.
				want := efCall(t, srv, &script, efUpstreamError(t, redType, redCode), route.path, route.body)

				if got.status != http.StatusBadRequest {
					t.Errorf("status = %d, want 400: %s", got.status, got.body)
				}
				if strings.Contains(got.body, "SYNTH") {
					t.Errorf("the upstream's credential reached the client:\n%s", got.body)
				}
				if got.status != want.status {
					t.Errorf("status = %d, want %d as without the credential", got.status, want.status)
				}
				for h, v := range want.headers {
					if got.headers[h] != v {
						t.Errorf("header %s = %q, want %q as without the credential", h, got.headers[h], v)
					}
				}
				if got.body != want.body {
					t.Errorf("answer changed beyond the credential:\n got: %s\nwant: %s", got.body, want.body)
				}
				if tc.secret && !strings.Contains(got.body, "provider.invalid") {
					t.Errorf("lost the host, which is diagnostic, not secret:\n%s", got.body)
				}
				if !tc.secret && route.name == "chat_completions" {
					efCheckControl(t, got.body, tc)
				}
			})
		}
	}
}

// efCheckControl checks that an ordinary type and code reach the client of
// chat completions exactly as the upstream sent them.
func efCheckControl(t *testing.T, body string, tc efCase) {
	t.Helper()
	var resp struct {
		Error struct {
			Type     string         `json:"type"`
			Code     string         `json:"code"`
			Metadata map[string]any `json:"metadata"`
		} `json:"error"`
	}
	if err := json.Unmarshal([]byte(body), &resp); err != nil {
		t.Fatalf("answer is not JSON: %v\n%s", err, body)
	}
	if resp.Error.Type != tc.errType {
		t.Errorf("error.type = %q, want %q", resp.Error.Type, tc.errType)
	}
	if resp.Error.Code != tc.code {
		t.Errorf("error.code = %q, want %q", resp.Error.Code, tc.code)
	}
	if got := resp.Error.Metadata["provider_type"]; got != tc.errType {
		t.Errorf("metadata.provider_type = %v, want %q", got, tc.errType)
	}
	if got := resp.Error.Metadata["provider_code"]; got != tc.code {
		t.Errorf("metadata.provider_code = %v, want %q", got, tc.code)
	}
}
