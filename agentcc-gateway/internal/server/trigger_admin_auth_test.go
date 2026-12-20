package server

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	ct "github.com/futureagi/agentcc-gateway/internal/connectortriggers"
)

func triggerAdminTestCredential(t *testing.T) (string, string) {
	t.Helper()
	raw := make([]byte, 32)
	if _, err := rand.Read(raw); err != nil {
		t.Fatal(err)
	}
	token := base64.RawURLEncoding.EncodeToString(raw)
	sum := sha256.Sum256([]byte(token))
	return token, hex.EncodeToString(sum[:])
}

type triggerAdminTestRoute struct {
	method, path, body string
	status             int
}

func triggerAdminTestRoutes(id string) []triggerAdminTestRoute {
	base := "/-/orgs/org-a/agents/agent-a/triggers"
	return []triggerAdminTestRoute{
		{"GET", base, "", 200},
		{"POST", base, `{"connectorId":"connection","event":"issue.created"}`, 201},
		{"GET", base + "/" + id, "", 200},
		{"PATCH", base + "/" + id, `{"enabled":true}`, 200},
		{"GET", base + "/" + id + "/deliveries", "", 200},
		{"POST", base + "/" + id + "/test", "{}", 202},
		{"DELETE", base + "/" + id, "", 204},
		{"GET", "/-/orgs/org-a/connectors/connection/trigger-events", "", 200},
	}
}

func triggerAdminOtherRoutes() []triggerAdminTestRoute {
	return []triggerAdminTestRoute{
		{"GET", "/-/keys", "", 401},
		{"GET", "/-/orgs/org-a/config", "", 401},
		{"GET", "/-/mcp/status", "", 401},
		{"GET", "/-/config", "", 401},
		{"POST", "/-/reload", "{}", 401},
	}
}

func triggerAdminTestCall(srv *Server, route triggerAdminTestRoute, token, actor string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(route.method, route.path, strings.NewReader(route.body))
	if token != "" {
		r.Header.Set("Authorization", "Bearer "+token)
	}
	r.Header.Set("X-Test-Actor", actor)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

func TestTriggerAdminCredentialAcceptedOnAllEightRoutes(t *testing.T) {
	for _, credential := range []string{"current", "next", "admin", "admin scope disabled"} {
		t.Run(credential, func(t *testing.T) {
			srv, service, _, _ := triggerRouteFixture(t, true)
			current, digest := triggerAdminTestCredential(t)
			next, nextDigest := triggerAdminTestCredential(t)
			admin, _ := triggerAdminTestCredential(t)
			srv.cfg.Admin.Token = admin
			srv.cfg.Admin.TriggerAdminTokenSHA256 = digest
			srv.cfg.Admin.TriggerAdminTokenSHA256Next = nextDigest
			token := map[string]string{"current": current, "next": next, "admin": admin, "admin scope disabled": admin}[credential]
			if credential == "admin scope disabled" {
				srv.cfg.Admin.TriggerAdminTokenSHA256 = ""
				srv.cfg.Admin.TriggerAdminTokenSHA256Next = ""
			}
			sub := triggerRouteCreate(t, service)
			for _, route := range triggerAdminTestRoutes(sub.ID) {
				w := triggerAdminTestCall(srv, route, token, "actor-a")
				if w.Code != route.status {
					t.Errorf("%s %s: status %d, want %d", route.method, route.path, w.Code, route.status)
				}
				for _, secret := range []string{current, next, admin, digest, nextDigest} {
					if strings.Contains(w.Body.String(), secret) || strings.Contains(w.Header().Get("Authorization"), secret) {
						t.Error("response exposed credential material")
					}
				}
			}
		})
	}
}

func TestTriggerAdminCredentialRefusedOutsideScope(t *testing.T) {
	srv := newCanonicalPathTestServer(t)
	current, digest := triggerAdminTestCredential(t)
	next, nextDigest := triggerAdminTestCredential(t)
	wrong, _ := triggerAdminTestCredential(t)
	srv.cfg.Admin.TriggerAdminTokenSHA256 = digest
	srv.cfg.Admin.TriggerAdminTokenSHA256Next = nextDigest
	for _, route := range triggerAdminOtherRoutes() {
		baseline := triggerAdminTestCall(srv, route, wrong, "actor-a")
		if baseline.Code != 401 {
			t.Fatalf("sampled admin route %s %s is not auth gated", route.method, route.path)
		}
		for _, token := range []string{current, next} {
			w := triggerAdminTestCall(srv, route, token, "actor-a")
			if w.Code != 401 || w.Body.String() != baseline.Body.String() {
				t.Errorf("%s %s: scoped credential changed the ordinary refusal", route.method, route.path)
			}
		}
	}
}

func TestTriggerAdminCredentialWrongOrDisabled(t *testing.T) {
	for _, enabled := range []bool{true, false} {
		name := "disabled"
		if enabled {
			name = "wrong digest"
		}
		t.Run(name, func(t *testing.T) {
			srv, _, _, store := triggerRouteFixture(t, true)
			current, digest := triggerAdminTestCredential(t)
			next, nextDigest := triggerAdminTestCredential(t)
			if enabled {
				_, srv.cfg.Admin.TriggerAdminTokenSHA256 = triggerAdminTestCredential(t)
				_, srv.cfg.Admin.TriggerAdminTokenSHA256Next = triggerAdminTestCredential(t)
			}
			for _, route := range triggerAdminTestRoutes("absent") {
				baseline := triggerAdminTestCall(srv, route, "", "actor-a")
				for _, token := range []string{current, next, digest, nextDigest} {
					w := triggerAdminTestCall(srv, route, token, "actor-a")
					if w.Code != 401 || w.Body.String() != baseline.Body.String() {
						t.Errorf("%s %s: status %d, want unchanged 401", route.method, route.path, w.Code)
					}
				}
			}
			if len(store.rows) != 0 {
				t.Fatal("unauthorized calls changed trigger state")
			}
		})
	}
}

func TestTriggerAdminCredentialRotationAndBearerSyntax(t *testing.T) {
	srv, _, _, _ := triggerRouteFixture(t, true)
	current, digest := triggerAdminTestCredential(t)
	next, nextDigest := triggerAdminTestCredential(t)
	route := triggerAdminTestRoutes("")[0]
	for _, phase := range []struct {
		name, current, next  string
		oldStatus, newStatus int
	}{
		{"current", digest, "", 200, 401},
		{"overlap", digest, nextDigest, 200, 200},
		{"next only", "", nextDigest, 401, 200},
		{"promoted", nextDigest, "", 401, 200},
		{"disabled", "", "", 401, 401},
	} {
		t.Run(phase.name, func(t *testing.T) {
			srv.cfg.Admin.TriggerAdminTokenSHA256 = phase.current
			srv.cfg.Admin.TriggerAdminTokenSHA256Next = phase.next
			for _, tc := range []struct {
				token  string
				status int
			}{{current, phase.oldStatus}, {next, phase.newStatus}} {
				if w := triggerAdminTestCall(srv, route, tc.token, "actor-a"); w.Code != tc.status {
					t.Errorf("rotation status %d, want %d", w.Code, tc.status)
				}
			}
		})
	}
	srv.cfg.Admin.TriggerAdminTokenSHA256 = digest
	for _, header := range []string{"", current, "Basic " + current, "Bearer", "Bearer ", "Bearer " + digest, "Bearer  " + current} {
		r := httptest.NewRequest("GET", route.path, nil)
		r.Header.Set("Authorization", header)
		r.Header.Set("X-Test-Actor", "actor-a")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, r)
		if w.Code != 401 || w.Body.String() != `{"error":"unauthorized"}` {
			t.Errorf("invalid bearer syntax: status %d, want existing 401", w.Code)
		}
	}
	// An absent global admin token must neither disable the scoped token nor
	// turn an empty bearer into a credential, even if its digest is configured.
	srv.cfg.Admin.Token = ""
	if w := triggerAdminTestCall(srv, route, current, "actor-a"); w.Code != 200 {
		t.Fatalf("scoped-only configuration: status %d", w.Code)
	}
	emptySum := sha256.Sum256(nil)
	srv.cfg.Admin.TriggerAdminTokenSHA256 = hex.EncodeToString(emptySum[:])
	for _, header := range []string{"", "Bearer "} {
		r := httptest.NewRequest("GET", route.path, nil)
		r.Header.Set("Authorization", header)
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, r)
		if w.Code != 401 || w.Body.String() != `{"error":"admin token not configured"}` {
			t.Error("missing credential did not retain the existing unconfigured-admin refusal")
		}
	}
}

type triggerAdminScopeProbe struct {
	*triggerRouteControl
	calls                 int
	org, agent, connector string
	deny, foreign         bool
}

func (c *triggerAdminScopeProbe) AdminScope(ctx context.Context, r *http.Request, org, agent, connector string) (ct.Scope, error) {
	c.calls++
	c.org, c.agent, c.connector = org, agent, connector
	if c.deny {
		return ct.Scope{}, &ct.Error{Status: 404, Code: "trigger_not_found"}
	}
	if c.foreign {
		return ct.Scope{Org: "org-b", Agent: agent, Actor: "actor-a"}, nil
	}
	return c.triggerRouteControl.AdminScope(ctx, r, org, agent, connector)
}

func TestTriggerAdminCredentialStillRequiresAdminScope(t *testing.T) {
	srv, service, control, store := triggerRouteFixture(t, true)
	token, digest := triggerAdminTestCredential(t)
	srv.cfg.Admin.TriggerAdminTokenSHA256 = digest
	probe := &triggerAdminScopeProbe{triggerRouteControl: control, deny: true}
	srv.SetConnectorTriggers(service, probe)
	for _, route := range triggerAdminTestRoutes("absent") {
		before := probe.calls
		w := triggerAdminTestCall(srv, route, token, "actor-a")
		if w.Code != 404 || !strings.Contains(w.Body.String(), `"code":"trigger_not_found"`) || probe.calls != before+1 {
			t.Errorf("%s %s did not defer to AdminScope", route.method, route.path)
		}
		wantAgent, wantConnector := "agent-a", ""
		if strings.HasSuffix(route.path, "/trigger-events") {
			wantAgent, wantConnector = "", "connection"
		}
		if probe.org != "org-a" || probe.agent != wantAgent || probe.connector != wantConnector {
			t.Error("AdminScope did not receive the path's org, agent and connector")
		}
	}
	before := probe.calls
	wrong, _ := triggerAdminTestCredential(t)
	if w := triggerAdminTestCall(srv, triggerAdminTestRoutes("")[0], wrong, "actor-a"); w.Code != 401 || probe.calls != before {
		t.Fatal("AdminScope ran before successful authentication")
	}
	if len(store.rows) != 0 {
		t.Fatal("refused scope changed trigger state")
	}
	probe.deny = false
	base := "/-/orgs/org-a/agents/agent-a/triggers"
	for _, tc := range []struct{ method, path, body, actor string }{
		{"GET", strings.Replace(base, "org-a", "org-b", 1), "", "actor-a"},
		{"GET", strings.Replace(base, "agent-a", "agent-b", 1), "", "actor-a"},
		{"GET", "/-/orgs/org-a/connectors/other/trigger-events", "", "actor-a"},
		{"GET", base, "", "actor-b"},
		{"POST", base, `{"connectorId":"other","event":"issue.created"}`, "actor-a"},
	} {
		w := triggerAdminTestCall(srv, triggerAdminTestRoute{tc.method, tc.path, tc.body, 404}, token, tc.actor)
		if w.Code != 404 {
			t.Errorf("foreign org/agent/connection/actor: status %d, want 404", w.Code)
		}
	}
	query := triggerAdminTestRoute{"GET", base + "?orgId=org-b&agentId=agent-b", "", 200}
	if w := triggerAdminTestCall(srv, query, token, "actor-a"); w.Code != 200 || probe.org != "org-a" || probe.agent != "agent-a" {
		t.Error("query parameters overrode path scope")
	}
	probe.foreign = true
	if w := triggerAdminTestCall(srv, triggerAdminTestRoutes("")[0], token, "actor-a"); w.Code != 404 {
		t.Error("a mismatched scope returned by the control plane was accepted")
	}
}

func TestTriggerAdminCredentialNeverEchoed(t *testing.T) {
	srv, _, _, _ := triggerRouteFixture(t, true)
	current, digest := triggerAdminTestCredential(t)
	next, nextDigest := triggerAdminTestCredential(t)
	admin, _ := triggerAdminTestCredential(t)
	wrong, wrongDigest := triggerAdminTestCredential(t)
	srv.cfg.Admin.Token = admin
	srv.cfg.Admin.TriggerAdminTokenSHA256 = digest
	srv.cfg.Admin.TriggerAdminTokenSHA256Next = nextDigest
	var logs bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(previous)
	secrets := []string{current, next, admin, wrong, digest, nextDigest, wrongDigest}
	for _, token := range []string{current, next, admin, wrong} {
		w := triggerAdminTestCall(srv, triggerAdminTestRoutes("")[0], token, "actor-a")
		want := 200
		if token == wrong {
			want = 401
		}
		if w.Code != want {
			t.Errorf("credential response status %d, want %d", w.Code, want)
		}
		for _, secret := range secrets {
			if strings.Contains(w.Body.String(), secret) {
				t.Error("response contains credential material")
			}
			for _, values := range w.Header() {
				for _, value := range values {
					if strings.Contains(value, secret) {
						t.Error("response header contains credential material")
					}
				}
			}
		}
	}
	for _, secret := range secrets {
		if strings.Contains(logs.String(), secret) {
			t.Error("logs contain credential material")
		}
	}
	for _, class := range []string{"credential_class=admin", "credential_class=trigger-admin"} {
		if !strings.Contains(logs.String(), class) {
			t.Errorf("missing credential-class audit field %s", class)
		}
	}
}
