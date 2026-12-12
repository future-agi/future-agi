package server

// The two gaps in the one URL rule set (models.RedactCredentials), seen
// through the real router:
//   - a base_url net/url refuses to parse (a bad %-escape in the userinfo, a
//     port that is not a number) comes back as Go's parse error, which quotes
//     the whole URL; it went out with its credential;
//   - an upstream error body used as the message is JSON, so its URL can be
//     written https:\/\/...; with no literal "://" it went out as written.
// Every other byte of the answer (status, type, code, the diagnostic text)
// stays as it is without a credential.

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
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
	rfOrg = "org-rf"
	rfKey = "sk-rf-caller"
)

// rfGateway is the whole gateway with one OpenAI provider at baseURL, for an
// org whose own provider config also points at baseURL.
func rfGateway(t *testing.T, baseURL string) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "rf", Key: rfKey, Owner: "t", KeyType: "byok",
		Metadata: map[string]string{"org_id": rfOrg},
	}}
	off := false
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: baseURL, APIKey: "config-file-key", APIFormat: "openai",
		Models: []string{"gpt-4o"}, AutoDiscover: &off,
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	tenants := tenant.NewStore()
	tenants.Set(rfOrg, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai": {APIKey: "org-key", Enabled: true, Models: []string{"gpt-4o"}},
	}})
	ks := auth.NewKeyStore(cfg.Auth)
	engine := pipeline.NewEngine(authplugin.New(ks, true))
	srv := New(cfg, "", registry, engine, ks, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv
}

// rfError is the error object of a gateway error answer.
type rfError struct {
	Message string `json:"message"`
	Type    string `json:"type"`
	Code    string `json:"code"`
}

func rfDecodeError(t *testing.T, body string) rfError {
	t.Helper()
	var env struct {
		Error rfError `json:"error"`
	}
	if err := json.Unmarshal([]byte(body), &env); err != nil {
		t.Fatalf("answer is not a JSON error: %v\n%s", err, body)
	}
	return env.Error
}

// A base_url that does not parse: the Assistants and vector store calls build
// their own request from it, and the parse error quotes it.
func TestRedactFinalUnparsableBaseURL(t *testing.T) {
	for _, tc := range []struct {
		name, baseURL string
		secret        bool
	}{
		{"password_bad_escape", "https://svc:SYNTHPWbadesc0401%zz@provider.invalid", true},
		{"user_only_bare_percent", "https://SYNTHUSERTOKEN0402%@provider.invalid", true},
		{"password_port_not_a_number", "https://svc:SYNTHPWport0403@provider.invalid:abc", true},
		// A port that is not a number may be a password's front (a "#" in
		// it), so it is redacted too; the host stays.
		{"port_not_a_number_only", "https://provider.invalid:abc", false},
	} {
		for _, call := range []struct{ name, method, path, body string }{
			{"create_run", http.MethodPost, "/v1/threads/thread_rf/runs", `{"assistant_id":"asst_rf"}`},
			{"get_run", http.MethodGet, "/v1/threads/thread_rf/runs/run_rf", ""},
			{"list_vector_store_files", http.MethodGet, "/v1/vector_stores/vs_rf/files", ""},
		} {
			t.Run(tc.name+"/"+call.name, func(t *testing.T) {
				srv := rfGateway(t, tc.baseURL)
				w := objCall(t, srv, call.method, call.path, rfKey, call.body, nil)
				got := w.Body.String()
				if w.Code < 400 {
					t.Fatalf("status %d, want the call to fail on the base_url: %s", w.Code, got)
				}
				if strings.Contains(got, "SYNTH") {
					t.Errorf("the base_url's credential reached the client:\n%s", got)
				}
				e := rfDecodeError(t, got)
				if !strings.Contains(e.Message, "provider.invalid") {
					t.Errorf("the host, which is diagnostic, was lost: %q", e.Message)
				}
				if !tc.secret && !strings.Contains(e.Message, "provider.invalid:REDACTED") {
					t.Errorf("a port that is not a number was not redacted: %q", e.Message)
				}
			})
		}
	}
}

// rfEscapedBodies are upstream error bodies that are not the OpenAI envelope,
// so the raw body becomes the message, with the URL JSON-escaped.
var rfEscapedBodies = []struct {
	name, body string
	secret     bool
}{
	{"key", `{"detail":"Post \"https:\/\/provider.invalid\/v1\/chat?alt=sse&key=SYNTHKEYesc0501\": connection refused"}`, true},
	{"sig", `{"detail":"blob https:\/\/provider.invalid\/blob\/c?sv=2024-11-04&sig=SYNTHSIGesc0502 expired"}`, true},
	{"api_key", `{"detail":"https:\/\/provider.invalid\/v1?api_key=SYNTHAPIKEYesc0503 rejected"}`, true},
	{"access_token", `{"detail":"https://provider.invalid/v1?access_token=SYNTHACCESSesc0504 rejected"}`, true},
	{"user_pass", `{"detail":"https:\/\/svc-account:SYNTHPASSesc0505@provider.invalid\/v1 refused"}`, true},
	{"user_only", `{"detail":"https:\/\/SYNTHUSERTOKENesc0506@provider.invalid\/v1 refused"}`, true},
	{"bad_percent_escape", `{"detail":"https:\/\/provider.invalid\/v1?key=SYNTHBADESCesc0507%zz rejected"}`, true},
	{"control", `{"detail":"see https:\/\/provider.invalid\/v1\/docs?page=2 for details"}`, false},
}

// rfChatWithUpstreamError sends one chat call through the gateway to an
// upstream that fails with 400 and body, and returns the client's answer.
func rfChatWithUpstreamError(t *testing.T, body string) *httptest.ResponseRecorder {
	t.Helper()
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		io.WriteString(w, body)
	}))
	t.Cleanup(up.Close)
	srv := rfGateway(t, up.URL)
	return objCall(t, srv, http.MethodPost, "/v1/chat/completions", rfKey,
		`{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`, nil)
}

// An upstream chat error whose body is not the OpenAI envelope: the raw body
// is the message, and its JSON-escaped URL carries the credential.
func TestRedactFinalEscapedURLInUpstreamBody(t *testing.T) {
	control := rfChatWithUpstreamError(t, rfEscapedBodies[len(rfEscapedBodies)-1].body)
	controlErr := rfDecodeError(t, control.Body.String())
	for _, tc := range rfEscapedBodies {
		t.Run(tc.name, func(t *testing.T) {
			w := rfChatWithUpstreamError(t, tc.body)
			got := w.Body.String()
			if w.Code != control.Code {
				t.Errorf("status %d, want %d as without a credential: %s", w.Code, control.Code, got)
			}
			if strings.Contains(got, "SYNTH") {
				t.Errorf("the upstream's credential reached the client:\n%s", got)
			}
			e := rfDecodeError(t, got)
			if e.Type != controlErr.Type || e.Code != controlErr.Code {
				t.Errorf("type/code = %s/%s, want %s/%s as without a credential", e.Type, e.Code, controlErr.Type, controlErr.Code)
			}
			if !strings.Contains(e.Message, `{"detail":`) {
				t.Fatalf("the upstream body is not the message: %q", e.Message)
			}
			// Only the credential changes; everything else is the upstream's.
			if want := models.RedactCredentials(e.Message); e.Message != want {
				t.Errorf("message is not the upstream body with its credential removed:\n got: %s\nwant: %s", e.Message, want)
			}
			if !tc.secret && !strings.Contains(e.Message, tc.body) {
				t.Errorf("control: the body was changed:\n got: %s\nwant it to contain: %s", e.Message, tc.body)
			}
			if tc.secret {
				before := tc.body[:strings.Index(tc.body, "https:")]
				if !strings.Contains(e.Message, before+"https:") {
					t.Errorf("the bytes before the URL changed:\n%s", e.Message)
				}
			}
		})
	}
}
