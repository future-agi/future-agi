package server

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A body with a model and max_tokens, which the handler accepts, but whose
// messages are not a list, which the Anthropic translator rejects when it
// unmarshals the request into its MessagesRequest (to_openai.go, RequestToCanonical).
const uninspectableMessagesBody = `{"model":"claude-sonnet-5-5","max_tokens":16,"stream":%v,"messages":"hidden-user-text"}`

// bodyRecordingUpstream is a native Anthropic upstream that keeps every body
// it was sent.
type bodyRecordingUpstream struct {
	mu     sync.Mutex
	bodies []string
}

func (u *bodyRecordingUpstream) received() []string {
	u.mu.Lock()
	defer u.mu.Unlock()
	return append([]string(nil), u.bodies...)
}

func uninspectableServer(t *testing.T, mode string) (*Server, *bodyRecordingUpstream) {
	t.Helper()
	return uninspectableServerFor(t, routeR2Org(routeR2Policy(mode, "block", "pii-detection", nil)))
}

// uninspectableOrgServer has no key policy, only an org-level pii check with the
// given action, which applies to every key of the org.
func uninspectableOrgServer(t *testing.T, action string) (*Server, *bodyRecordingUpstream) {
	t.Helper()
	org := routeR2Org()
	org.Checks = map[string]*tenant.GuardrailCheck{
		"pii-detection": {Enabled: true, Action: action, ConfidenceThreshold: .8, Config: map[string]interface{}{"max_entities": 1}},
	}
	return uninspectableServerFor(t, org)
}

func uninspectableServerFor(t *testing.T, org *tenant.GuardrailConfig) (*Server, *bodyRecordingUpstream) {
	t.Helper()
	rec := &bodyRecordingUpstream{}
	reply := &dialectUpstream{reply: "safe reply"}
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if r.Method == http.MethodPost {
			rec.mu.Lock()
			rec.bodies = append(rec.bodies, string(body))
			rec.mu.Unlock()
		}
		r.Body = io.NopCloser(bytes.NewReader(body))
		reply.ServeHTTP(w, r)
	}))
	t.Cleanup(up.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "selected", Key: "sk-agentcc-r2-a", KeyType: "internal", Metadata: map[string]string{"org_id": "org-r2"}},
		{Name: "unselected", Key: "sk-agentcc-r2-b", KeyType: "internal", Metadata: map[string]string{"org_id": "org-r2"}},
	}
	cfg.Providers["anthropic"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "synthetic", APIFormat: "anthropic", Models: []string{"claude-sonnet-5-5"}}
	cfg.Guardrails = config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second}
	store := tenant.NewStore()
	store.Set("org-r2", &tenant.OrgConfig{Guardrails: org})
	gr := guardrails.NewEngine(cfg.Guardrails, nil)
	factory := func(name string, c map[string]interface{}) guardrails.Guardrail { return pii.New(c) }
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true), guardrails.NewPlugin(gr, nil, factory, nil, store)), keys, gr, nil, nil, testModelDBPtr(), store, nil)
	srv.ready.Store(true)
	return srv, rec
}

// Test A: with a selected blocking check the unreadable body is refused as an
// Anthropic 400 with the fixed message, and the provider is never called.
// Without the fix the refusal is the OpenAI-shaped 403 guardrail error, so the
// status assertion fails.
func TestAnthropicUninspectableBodyRefusedUnderBlockingPolicy(t *testing.T) {
	for _, stream := range []bool{false, true} {
		name := "non-stream"
		if stream {
			name = "stream"
		}
		t.Run(name, func(t *testing.T) {
			srv, upstream := uninspectableServer(t, "enforce")
			body := strings.Replace(uninspectableMessagesBody, "%v", map[bool]string{false: "false", true: "true"}[stream], 1)
			assertUninspectableRefusal(t, routeR2Send(srv, "/v1/messages", body, "a"), upstream)
		})
	}
}

func assertUninspectableRefusal(t *testing.T, w *httptest.ResponseRecorder, upstream *bodyRecordingUpstream) {
	t.Helper()
	if w.Code != http.StatusBadRequest {
		t.Fatalf("status=%d want 400: %s", w.Code, w.Body.String())
	}
	var got struct {
		Type  string `json:"type"`
		Error struct {
			Type    string `json:"type"`
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
		t.Fatalf("not an Anthropic error body: %v: %s", err, w.Body.String())
	}
	if got.Type != "error" || got.Error.Type != "invalid_request_error" {
		t.Fatalf("error shape = %+v", got)
	}
	if got.Error.Message != anthropicUninspectableMessage {
		t.Fatalf("message = %q want %q", got.Error.Message, anthropicUninspectableMessage)
	}
	if strings.Contains(w.Body.String(), "hidden-user-text") {
		t.Fatalf("body content echoed: %s", w.Body.String())
	}
	if n := len(upstream.received()); n != 0 {
		t.Fatalf("provider called %d times, want 0", n)
	}
}

// Test C: an org rule with a block action refuses the same way. Without the
// plugin refusal the org check runs on a nil view and the body is forwarded, so
// the status assertion (200, not 400) and the upstream-count assertion fail.
func TestAnthropicUninspectableBodyRefusedUnderOrgBlockRule(t *testing.T) {
	for _, stream := range []bool{false, true} {
		name := "non-stream"
		if stream {
			name = "stream"
		}
		t.Run(name, func(t *testing.T) {
			srv, upstream := uninspectableOrgServer(t, "block")
			body := strings.Replace(uninspectableMessagesBody, "%v", map[bool]string{false: "false", true: "true"}[stream], 1)
			assertUninspectableRefusal(t, routeR2Send(srv, "/v1/messages", body, "b"), upstream)
		})
	}
}

// Test D: an org rule that only warns or logs does not refuse; the body is
// forwarded byte for byte. Fails if the refusal is widened to non-block actions.
func TestAnthropicUninspectableBodyForwardedUnderOrgNonBlockRule(t *testing.T) {
	for _, action := range []string{"warn", "log"} {
		for _, stream := range []bool{false, true} {
			name := action + "/non-stream"
			if stream {
				name = action + "/stream"
			}
			t.Run(name, func(t *testing.T) {
				srv, upstream := uninspectableOrgServer(t, action)
				body := strings.Replace(uninspectableMessagesBody, "%v", map[bool]string{false: "false", true: "true"}[stream], 1)
				w := routeR2Send(srv, "/v1/messages", body, "b")
				if w.Code != http.StatusOK {
					t.Fatalf("status=%d want 200: %s", w.Code, w.Body.String())
				}
				if got := upstream.received(); len(got) != 1 || got[0] != body {
					t.Fatalf("upstream bodies = %q, want exactly [%q]", got, body)
				}
			})
		}
	}
}

// Test B: with no inspecting policy (an unselected key, or a monitor-mode
// policy) the body is forwarded byte for byte. This is the behaviour before
// the change too; it fails only if the refusal is widened to every call.
func TestAnthropicUninspectableBodyForwardedWithoutBlockingPolicy(t *testing.T) {
	for _, tc := range []struct{ name, mode, key string }{
		{"unselected-key", "enforce", "b"},
		{"monitor-policy", "monitor", "a"},
	} {
		for _, stream := range []bool{false, true} {
			name := tc.name + "/non-stream"
			if stream {
				name = tc.name + "/stream"
			}
			t.Run(name, func(t *testing.T) {
				srv, upstream := uninspectableServer(t, tc.mode)
				body := strings.Replace(uninspectableMessagesBody, "%v", map[bool]string{false: "false", true: "true"}[stream], 1)
				w := routeR2Send(srv, "/v1/messages", body, tc.key)

				if w.Code != http.StatusOK {
					t.Fatalf("status=%d want 200: %s", w.Code, w.Body.String())
				}
				got := upstream.received()
				if len(got) != 1 || got[0] != body {
					t.Fatalf("upstream bodies = %q, want exactly [%q]", got, body)
				}
			})
		}
	}
}
