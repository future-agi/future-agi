package server

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	ct "github.com/futureagi/agentcc-gateway/internal/connectortriggers"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A deterministic crypto/rand.Text-shaped opaque endpoint, never a server slug.
const triggerRouteEndpointID = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"

type triggerRouteStore struct {
	mu   sync.Mutex
	rows map[string][]byte
	fail bool
}

func (s *triggerRouteStore) Load(_ context.Context, org string) ([]byte, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.fail {
		return nil, errors.New("private store detail")
	}
	return bytes.Clone(s.rows[org]), nil
}
func (s *triggerRouteStore) CompareSwap(_ context.Context, org string, old, next []byte) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.fail {
		return false, errors.New("private store detail")
	}
	if !bytes.Equal(old, s.rows[org]) {
		return false, nil
	}
	s.rows[org] = bytes.Clone(next)
	return true, nil
}

type triggerRouteControl struct {
	active    bool
	endpoints int
	err       error
}

func (c *triggerRouteControl) Resolve(_ context.Context, scope ct.Scope, connector, event, id string) (ct.Binding, error) {
	if c.err != nil {
		return ct.Binding{}, c.err
	}
	if scope.Org != "org-a" || (scope.Agent != "" && scope.Agent != "agent-a") || scope.Actor != "actor-a" || connector != "connection" {
		return ct.Binding{}, &ct.Error{Status: 404, Code: "trigger_not_found"}
	}
	prefix := ""
	e := manifest.TriggerEvent{Event: "issue.created", Description: "Synthetic event", Delivery: "webhook", Signature: manifest.TriggerSignature{Scheme: "hmac-sha256", Header: "X-Fixture", Prefix: &prefix, Format: "raw"}, Payload: manifest.TriggerPayload{EventIDPointer: "/id", EventTypePointer: "/type"}}
	for _, fact := range []string{"event", "description", "delivery", "signature.scheme", "signature.header", "signature.prefix", "signature.format", "payload.eventIdPointer", "payload.eventTypePointer"} {
		e.Sources = append(e.Sources, manifest.Source{Fact: fact, URL: "https://fixture.example/webhooks", FetchedAt: "2026-01-01"})
	}
	return ct.Binding{Endpoint: ct.Endpoint{Org: scope.Org, Account: "account", ConnectorID: connector, ProviderID: "fixture", ID: triggerRouteEndpointID, KeyEpoch: "epoch", Event: event}, Agent: scope.Agent, Active: c.active, Owner: scope.Actor, Personal: true, Destination: "https://receiver.example/run", SecretRef: "ref-" + id, App: &manifest.App{ID: "fixture", Vendor: manifest.Vendor{Domains: []string{"fixture.example"}}}, Provider: &manifest.Provider{ID: "fixture", App: "fixture", Triggers: &manifest.Triggers{Events: []manifest.TriggerEvent{e}}}, AdapterAuthorized: func(manifest.TriggerEvent) bool { return true }}, nil
}
func (c *triggerRouteControl) ResolveEndpoint(_ context.Context, id string) (ct.Endpoint, ct.Vendor, []byte, error) {
	c.endpoints++
	if c.err != nil {
		return ct.Endpoint{}, ct.Vendor{}, nil, c.err
	}
	if id != triggerRouteEndpointID || !c.active {
		return ct.Endpoint{}, ct.Vendor{}, nil, &ct.Error{Status: 404, Code: "trigger_not_found"}
	}
	return ct.Endpoint{Org: "org-a", Account: "account", ConnectorID: "connection", ProviderID: "fixture", ID: id, KeyEpoch: "epoch", Event: "issue.created"}, ct.Vendor{Scheme: "hmac-sha256", Header: "X-Fixture", Format: "raw", Event: "issue.created", EventIDPointer: "/id", EventTypePointer: "/type"}, []byte(strings.Repeat("v", 32)), nil
}
func (*triggerRouteControl) SigningKey(context.Context, ct.Binding) ([]byte, error) {
	return []byte(strings.Repeat("s", 32)), nil
}
func (*triggerRouteControl) Organizations(context.Context) ([]string, error) {
	return []string{"org-a"}, nil
}
func (c *triggerRouteControl) ConnectedApps(_ context.Context, _ *http.Request, org string) ([]ct.ConnectedApp, error) {
	if c.err != nil || org != "org-a" {
		return nil, errors.Join(c.err, &ct.Error{Status: 404, Code: "trigger_not_found"})
	}
	return []ct.ConnectedApp{{ConnectorID: "connection", Title: "Fixture", Events: []ct.AppEvent{{EventDescriptor: ct.EventDescriptor{Event: "issue.created"}, Delivery: "webhook"}}}}, nil
}
func (*triggerRouteControl) AdminScope(_ context.Context, r *http.Request, org, agent, connector string) (ct.Scope, error) {
	// A control-plane double, not a production trust rule for actor headers.
	if org != "org-a" || (agent != "" && agent != "agent-a") || (connector != "" && connector != "connection") || r.Header.Get("X-Test-Actor") != "actor-a" {
		return ct.Scope{}, &ct.Error{Status: 404, Code: "trigger_not_found"}
	}
	return ct.Scope{Org: org, Agent: agent, Actor: "actor-a"}, nil
}
func triggerRouteFixture(t *testing.T, auth bool, configure ...func(*config.Config)) (*Server, *ct.Service, *triggerRouteControl, *triggerRouteStore) {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Admin.Token = "synthetic-admin"
	cfg.Auth.Enabled = auth
	cfg.LicenseAuth.Enabled = auth
	if auth {
		_, cfg.LicenseAuth.PublicKey = signLicenseToken(t, "turing_small")
		cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "trigger-route", Key: routeTestKey, KeyType: "internal"}}
	}
	for _, apply := range configure {
		apply(cfg)
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil)
	releaseTestServer(t, srv)
	control := &triggerRouteControl{active: true}
	store := &triggerRouteStore{rows: map[string][]byte{}}
	codec, err := mcp.NewStateCodec([]string{strings.Repeat("c", 32)}, false)
	if err != nil {
		t.Fatal(err)
	}
	service := &ct.Service{Store: store, Resolver: control, Codec: codec}
	srv.SetConnectorTriggers(service, control)
	return srv, service, control, store
}
func triggerRouteCall(srv *Server, method, path, body string, admin bool) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	if admin {
		r.Header.Set("Authorization", "Bearer synthetic-admin")
		r.Header.Set("X-Test-Actor", "actor-a")
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}
func triggerRouteCreate(t *testing.T, s *ct.Service) ct.Subscription {
	t.Helper()
	sub, err := s.Create(context.Background(), ct.Scope{Org: "org-a", Agent: "agent-a", Actor: "actor-a"}, []byte(`{"connectorId":"connection","event":"issue.created"}`))
	if err != nil {
		t.Fatal(err)
	}
	return sub
}
func triggerSignedRequest(path, body string) *http.Request {
	r := httptest.NewRequest("POST", path, strings.NewReader(body))
	h := hmac.New(sha256.New, []byte(strings.Repeat("v", 32)))
	_, _ = h.Write([]byte(body))
	r.Header.Set("X-Fixture", hex.EncodeToString(h.Sum(nil)))
	return r
}
func TestTriggerIngressMount(t *testing.T) {
	srv, service, control, _ := triggerRouteFixture(t, true)
	triggerRouteCreate(t, service)
	path := "/v1/connectors/triggers/" + triggerRouteEndpointID
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, triggerSignedRequest(path, `{"id":"e1","type":"issue.created"}`))
	if w.Code != 202 {
		t.Fatalf("signed ingress=%d %s", w.Code, w.Body)
	}
	for _, tc := range []struct{ method, path string }{
		{"GET", path}, {"POST", path + "/"}, {"POST", path + "/suffix"},
		{"POST", "/v1/connectors/triggers/%41" + triggerRouteEndpointID[1:]},
		{"POST", "/v1/connectors%2ftriggers/" + triggerRouteEndpointID},
		{"POST", "/v1//connectors/triggers/" + triggerRouteEndpointID},
		{"POST", "/v1/./connectors/triggers/" + triggerRouteEndpointID},
		{"POST", "/v1/connectors/triggers/proxy"}, {"POST", "/v1/connectors/triggers/endpoint"},
		{"POST", "/v1/connectors/triggers/" + strings.ToLower(triggerRouteEndpointID)},
		{"POST", "/v1/connectors/triggers/" + triggerRouteEndpointID[:25]},
		{"POST", "/v1/connectors/triggers/" + strings.Repeat("A", 257)},
		{"POST", "/v1/connectors/triggers/" + triggerRouteEndpointID[:25] + "0"},
		{"POST", "/v1/connectors/triggers/" + triggerRouteEndpointID[:25] + "_"},
		{"POST", "/v1/connectors/triggers/" + triggerRouteEndpointID[:25] + "-"},
		{"POST", "/v1/connectors/connection/proxy"}, {"GET", "/v1/models"},
	} {
		before := control.endpoints
		got := triggerRouteCall(srv, tc.method, tc.path, `{}`, false)
		if got.Code != 401 || control.endpoints != before {
			t.Errorf("%s %s bypassed ordinary gates: %d %s", tc.method, tc.path, got.Code, got.Body)
		}
	}
}

// A gateway key is neither needed nor sufficient for vendor ingress. Its IP
// restrictions, org and scopes must not replace the endpoint's own authority.
func TestTriggerIngressSignatureAuthentication(t *testing.T) {
	srv, service, _, _ := triggerRouteFixture(t, true, func(cfg *config.Config) {
		cfg.IPACL = config.IPACLConfig{Enabled: true, Deny: []string{ipGlobalDenied}}
		cfg.Auth.Keys = append(cfg.Auth.Keys,
			config.AuthKeyConfig{Name: "listed", Key: ipGateKeyListed, KeyType: "internal", AllowedIPs: []string{"203.0.113.0/24"}},
			config.AuthKeyConfig{Name: "org", Key: ipGateKeyOrg, KeyType: "internal", Metadata: map[string]string{"org_id": ipGateOrg}},
			config.AuthKeyConfig{Name: "scoped", Key: scopedKey, KeyType: "internal", Metadata: map[string]string{"scopes": "mcp,models"}},
		)
	})
	_ = srv.TenantStore.Set(ipGateOrg, &tenant.OrgConfig{IPACL: &tenant.IPACLConfig{Enabled: true, Allow: []string{"198.51.100.0/24"}}})
	triggerRouteCreate(t, service)
	path := "/v1/connectors/triggers/" + triggerRouteEndpointID
	for _, tc := range []struct{ name, key string }{
		{"no key", ""}, {"wrong key", "not-a-gateway-key"}, {"valid key", routeTestKey},
		{"outside key IP list", ipGateKeyListed}, {"outside key org ACL", ipGateKeyOrg}, {"out of scope", scopedKey},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, signature := range []string{"valid", "missing", "invalid"} {
				r := triggerSignedRequest(path, `{"id":"e1","type":"issue.created"}`)
				r.RemoteAddr = ipOutside + ":41234"
				if tc.key != "" {
					r.Header.Set("Authorization", "Bearer "+tc.key)
				}
				switch signature {
				case "missing":
					r.Header.Del("X-Fixture")
				case "invalid":
					r.Header.Set("X-Fixture", strings.Repeat("0", 64))
				}
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, r)
				if signature == "valid" {
					if w.Code != http.StatusAccepted {
						t.Fatalf("signed ingress: %d %s", w.Code, w.Body)
					}
				} else if w.Code != http.StatusUnauthorized || errorCode(t, w) != "signature_invalid" {
					t.Fatalf("%s signature: %d %s", signature, w.Code, w.Body)
				}
				if challenge := w.Header().Get("WWW-Authenticate"); challenge != "" {
					t.Fatalf("ingress challenged for a gateway key: %q", challenge)
				}
			}
		})
	}
	state, err := service.Snapshot(context.Background(), "org-a")
	if err != nil {
		t.Fatal(err)
	}
	if len(state.Jobs) != 1 {
		t.Fatalf("signature/replay contract: jobs=%d, want 1", len(state.Jobs))
	}
}

// Global IP policy applies even without a service/control plane and before any
// endpoint or signature lookup, using the same trusted-proxy policy as KeyAuth.
func TestTriggerIngressGlobalIPACLPrecedesAvailability(t *testing.T) {
	for _, auth := range []bool{false, true} {
		for _, availability := range []string{"available", "no-service", "no-control-plane"} {
			name := availability + "/auth-off"
			if auth {
				name = availability + "/auth-on"
			}
			t.Run(name, func(t *testing.T) {
				srv, service, control, _ := triggerRouteFixture(t, auth, func(cfg *config.Config) {
					cfg.IPACL = config.IPACLConfig{Enabled: true, Deny: []string{ipGlobalDenied}}
					cfg.Server.TrustedProxies = []string{"10.0.0.0/8"}
				})
				wantStatus, wantCode := http.StatusUnauthorized, "signature_invalid"
				switch availability {
				case "no-service":
					srv.SetConnectorTriggers(nil, control)
					wantStatus, wantCode = http.StatusNotFound, "trigger_not_available"
				case "no-control-plane":
					srv.SetConnectorTriggers(service, nil)
					wantStatus, wantCode = http.StatusServiceUnavailable, "trigger_unavailable"
				}
				for _, tc := range []struct {
					name, peer, forwarded string
					denied                bool
				}{
					{"denied peer with forged headers", ipGlobalDenied, ipOutside, true},
					{"denied client behind trusted proxy", ipGateProxy, ipOutside + ", " + ipGlobalDenied, true},
					{"allowed peer ignores forged denial", ipOutside, ipGlobalDenied, false},
					{"allowed client behind trusted proxy", ipGateProxy, ipGlobalDenied + ", " + ipOutside, false},
				} {
					r := httptest.NewRequest(http.MethodPost, "/v1/connectors/triggers/"+triggerRouteEndpointID, strings.NewReader(`{}`))
					r.RemoteAddr = tc.peer + ":41234"
					r.Header.Set("X-Forwarded-For", tc.forwarded)
					r.Header.Set("X-Real-IP", ipOutside)
					before := control.endpoints
					w := httptest.NewRecorder()
					srv.httpServer.Handler.ServeHTTP(w, r)
					wantLookups := 0
					if tc.denied {
						requireIPRefusal(t, w, aclRefusal, tc.name)
					} else {
						if w.Code != wantStatus || errorCode(t, w) != wantCode {
							t.Fatalf("%s: want %d %s, got %d %s", tc.name, wantStatus, wantCode, w.Code, w.Body)
						}
						if availability == "available" {
							wantLookups = 1
						}
					}
					if got := control.endpoints - before; got != wantLookups {
						t.Fatalf("%s: endpoint lookups=%d, want %d", tc.name, got, wantLookups)
					}
				}
			})
		}
	}
}

func TestTriggerEndpointIDFormat(t *testing.T) {
	for _, id := range []string{triggerRouteEndpointID, "234567" + strings.Repeat("A", 20), strings.Repeat("A", 256)} {
		r := httptest.NewRequest("POST", "/v1/connectors/triggers/"+id, nil)
		if got := triggerEndpointID(r); got != id {
			t.Errorf("opaque endpoint=%q want %q", got, id)
		}
	}
}

func TestTriggerIngressDoesNotShadowProxy(t *testing.T) {
	srv, _, control, _ := triggerRouteFixture(t, true)
	// Wrap the real registered proxy handler, retaining its refusal behavior.
	// This also verifies the router passes the path's serverId, not query input.
	var reached []string
	wrapped := 0
	for _, candidates := range srv.router.paramIndex {
		for i := range candidates {
			route := &candidates[i]
			if route.method != "POST" || len(route.parts) != 4 || route.parts[2].value != "serverId" || route.parts[3].value != "proxy" {
				continue
			}
			next := route.handler
			route.handler = func(w http.ResponseWriter, r *http.Request) {
				reached = append(reached, r.URL.Query().Get("serverId"))
				next(w, r)
			}
			wrapped++
		}
	}
	if wrapped != 1 {
		t.Fatalf("registered proxy handlers=%d", wrapped)
	}
	for _, id := range []string{"triggers", "connection"} {
		t.Run(id, func(t *testing.T) {
			path := "/v1/connectors/" + id + "/proxy?serverId=other"
			before := control.endpoints
			for _, key := range []string{"", "wrong-key", "invalid.license.token", routeTestKey} {
				reached = nil
				// A vendor signature cannot grant access to this non-ingress route.
				r := triggerSignedRequest(path, `{}`)
				if key != "" {
					r.Header.Set("Authorization", "Bearer "+key)
				}
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, r)
				if control.endpoints != before {
					t.Fatal("proxy request resolved a trigger endpoint")
				}
				if key != routeTestKey {
					if w.Code != 401 || len(reached) != 0 {
						t.Fatalf("proxy bypassed authentication: %d reached=%v", w.Code, reached)
					}
				} else if len(reached) != 1 || reached[0] != id || w.Code != 401 || !strings.Contains(w.Body.String(), `"code":"proxy_unauthorized"`) {
					t.Fatalf("authenticated proxy did not reach its handler: %d %s reached=%v", w.Code, w.Body, reached)
				}
			}
		})
	}
}
func TestTriggerIngressVerificationAndAtomicAcceptance(t *testing.T) {
	srv, service, _, store := triggerRouteFixture(t, false)
	triggerRouteCreate(t, service)
	for _, tc := range []struct {
		path, body string
		sign       bool
		code       int
	}{{triggerRouteEndpointID, `{`, false, 401}, {triggerRouteEndpointID, `{`, true, 400}, {strings.Repeat("2", 26), `{}`, true, 404}, {triggerRouteEndpointID, strings.Repeat("x", ct.MaxBodyBytes+1), false, 413}} {
		r := triggerSignedRequest("/v1/connectors/triggers/"+tc.path, tc.body)
		r.ContentLength = -1
		if !tc.sign {
			r.Header.Del("X-Fixture")
		}
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, r)
		if w.Code != tc.code {
			t.Errorf("%s signed=%v got %d want %d", tc.path, tc.sign, w.Code, tc.code)
		}
	}
	state, _ := service.Snapshot(context.Background(), "org-a")
	if len(state.Jobs) != 0 || len(state.Replays) != 0 {
		t.Fatal("unverified traffic mutated state")
	}
	body := `{"id":"e1","type":"issue.created","org":"org-b"}`
	for range 2 {
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, triggerSignedRequest("/v1/connectors/triggers/"+triggerRouteEndpointID+"?orgId=org-b", body))
		if w.Code != 202 {
			t.Fatalf("accept=%d %s", w.Code, w.Body)
		}
	}
	state, _ = service.Snapshot(context.Background(), "org-a")
	if len(state.Jobs) != 1 {
		t.Fatalf("duplicate fanout=%d", len(state.Jobs))
	}
	store.fail = true
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, triggerSignedRequest("/v1/connectors/triggers/"+triggerRouteEndpointID, `{"id":"e2","type":"issue.created"}`))
	if w.Code != 503 || strings.Contains(w.Body.String(), "private") {
		t.Fatalf("outage=%d %s", w.Code, w.Body)
	}
}
func TestTriggerWorkspaceRoutes(t *testing.T) {
	srv, _, control, _ := triggerRouteFixture(t, false)
	base := "/-/orgs/org-a/agents/agent-a/triggers"
	if got := triggerRouteCall(srv, "GET", base, "", false); got.Code != 401 {
		t.Fatal("missing admin accepted")
	}
	got := triggerRouteCall(srv, "GET", base, "", true)
	if got.Code != 200 || strings.TrimSpace(got.Body.String()) != "[]" {
		t.Fatalf("empty DTO=%d %s", got.Code, got.Body)
	}
	got = triggerRouteCall(srv, "POST", base, `{"connectorId":"connection","event":"issue.created"}`, true)
	var sub ct.Subscription
	_ = json.Unmarshal(got.Body.Bytes(), &sub)
	if got.Code != 201 || sub.ID == "" || !sub.Enabled {
		t.Fatalf("create=%d %s", got.Code, got.Body)
	}
	for _, tc := range []struct {
		method, path, body string
		code               int
		contains           string
	}{
		{"GET", "/-/orgs/org-a/connectors/connection/trigger-events", "", 200, `"event":"issue.created"`},
		{"GET", base + "/" + sub.ID + "/deliveries", "", 200, `"items":[]`},
		{"POST", base + "/" + sub.ID + "/test", "", 202, `"deliveryId":`},
		{"POST", base + "/" + sub.ID + "/deliveries/unknown/redrive", `{"by":"account-1"}`, 409, `"code":"delivery_not_kept"`},
		{"POST", base + "/" + sub.ID + "/deliveries/unknown/redrive", "", 409, `"code":"delivery_not_kept"`},
		{"POST", base + "/" + sub.ID + "/deliveries/unknown/redrive", `{"destination":"https://example.test"}`, 400, `"code":"invalid_body"`},
		{"POST", strings.Replace(base, "org-a", "org-b", 1) + "/" + sub.ID + "/deliveries/unknown/redrive", "", 404, `"code":"trigger_not_found"`},
		{"POST", base, `{"connectorId":"connection","event":"unknown"}`, 400, `"code":"event_unknown"`},
		{"POST", base, `{"connectorId":"connection","event":"issue.created","filter":{"/x":1}}`, 400, `"code":"filter_invalid"`},
		{"PATCH", base + "/" + sub.ID, `{"enabled":null}`, 400, `"code":"invalid_body"`},
		{"PATCH", base + "/" + sub.ID, `{"enabled":false,"filter":{}}`, 200, `"enabled":false`},
		{"GET", strings.Replace(base, "org-a", "org-b", 1) + "/" + sub.ID + "/deliveries", "", 404, `"code":"trigger_not_found"`},
		{"GET", base + "?orgId=org-b&agentId=agent-b", "", 200, sub.ID},
	} {
		got := triggerRouteCall(srv, tc.method, tc.path, tc.body, true)
		if got.Code != tc.code || !strings.Contains(got.Body.String(), tc.contains) {
			t.Errorf("%s %s=%d %s", tc.method, tc.path, got.Code, got.Body)
		}
	}
	control.active = false
	got = triggerRouteCall(srv, "POST", base, `{"connectorId":"connection","event":"issue.created"}`, true)
	if got.Code != 409 || !strings.Contains(got.Body.String(), "connector_not_connected") {
		t.Fatalf("disconnected=%d %s", got.Code, got.Body)
	}
	got = triggerRouteCall(srv, "DELETE", base+"/"+sub.ID, "", true)
	if got.Code != 204 || got.Body.Len() != 0 {
		t.Fatalf("delete=%d %s", got.Code, got.Body)
	}
	control.err = errors.New("private control-plane detail")
	got = triggerRouteCall(srv, "GET", "/-/orgs/org-a/connectors/connection/trigger-events", "", true)
	if got.Code != 503 || strings.Contains(got.Body.String(), "private") {
		t.Fatalf("outage=%d %s", got.Code, got.Body)
	}
}
func TestTriggerRouteListsEveryConnectedApp(t *testing.T) {
	srv, _, control, _ := triggerRouteFixture(t, true)
	path := "/-/orgs/org-a/connectors/-/trigger-events"
	got := triggerRouteCall(srv, "GET", path, "", true)
	if got.Code != 200 || strings.TrimSpace(got.Body.String()) != `[{"connectorId":"connection","title":"Fixture","events":[{"event":"issue.created","description":"","delivery":"webhook"}]}]` {
		t.Fatalf("list=%d %s", got.Code, got.Body)
	}
	if got = triggerRouteCall(srv, "GET", path, "", false); got.Code != 401 {
		t.Fatalf("without the admin credential=%d %s", got.Code, got.Body)
	}
	if got = triggerRouteCall(srv, "GET", strings.Replace(path, "org-a", "org-b", 1), "", true); got.Code != 404 || !strings.Contains(got.Body.String(), "trigger_not_found") {
		t.Fatalf("unknown org=%d %s", got.Code, got.Body)
	}
	// "-" is every app in this list only: no trigger can be made for it.
	if got = triggerRouteCall(srv, "POST", "/-/orgs/org-a/agents/agent-a/triggers", `{"connectorId":"-","event":"issue.created"}`, true); got.Code != 404 {
		t.Fatalf("create for every app=%d %s", got.Code, got.Body)
	}
	control.err = &ct.Error{Status: 503, Code: "trigger_unavailable"}
	if got = triggerRouteCall(srv, "GET", path, "", true); got.Code != 503 {
		t.Fatalf("settings not loaded=%d %s", got.Code, got.Body)
	}
}
func TestTriggerRouteErrorsNeverExposeDiagnostics(t *testing.T) {
	for _, err := range []error{errors.New("synthetic_private_signing_material"), &ct.Error{Status: 400, Code: "synthetic_private_signing_material"}, &ct.Error{Status: 500, Code: "trigger_not_found"}} {
		w := httptest.NewRecorder()
		triggerReply(w, 0, nil, err)
		if w.Code != 503 || !strings.Contains(w.Body.String(), `"code":"trigger_unavailable"`) || strings.Contains(w.Body.String(), "synthetic_private") {
			t.Fatalf("unsafe diagnostics=%d %s", w.Code, w.Body)
		}
	}
}

type triggerRevokingBody struct {
	*strings.Reader
	control *triggerRouteControl
}

func (b triggerRevokingBody) Read(p []byte) (int, error) {
	b.control.active = false
	return b.Reader.Read(p)
}
func (b triggerRevokingBody) Close() error { return nil }
func TestTriggerIngressRechecksBindingBeforeAcceptance(t *testing.T) {
	srv, service, control, _ := triggerRouteFixture(t, false)
	triggerRouteCreate(t, service)
	body := `{"id":"e-revoked","type":"issue.created"}`
	r := triggerSignedRequest("/v1/connectors/triggers/"+triggerRouteEndpointID, body)
	r.Body = triggerRevokingBody{strings.NewReader(body), control}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	state, _ := service.Snapshot(context.Background(), "org-a")
	if w.Code != 404 || len(state.Jobs) != 0 || len(state.Replays) != 0 {
		t.Fatalf("revoked while reading accepted: %d %+v", w.Code, state)
	}
}
func TestTriggerWorkspaceQuotaAndPagination(t *testing.T) {
	srv, service, _, _ := triggerRouteFixture(t, false)
	base := "/-/orgs/org-a/agents/agent-a/triggers"
	sub := triggerRouteCreate(t, service)
	for range 19 {
		triggerRouteCreate(t, service)
	}
	got := triggerRouteCall(srv, "POST", base, `{"connectorId":"connection","event":"issue.created"}`, true)
	if got.Code != 429 || !strings.Contains(got.Body.String(), `"code":"trigger_limit_reached"`) {
		t.Fatalf("quota=%d %s", got.Code, got.Body)
	}
	at := time.Now().UTC()
	if err := service.Update(context.Background(), "org-a", func(state *ct.State) error {
		state.Receipts[sub.ID] = []ct.Delivery{{ID: "d1", At: at, Status: "delivered", RunID: "run-fixture"}, {ID: "d2", At: at.Add(time.Second), Status: "failed", Error: "receiver_refused"}}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	got = triggerRouteCall(srv, "GET", base+"/"+sub.ID+"/deliveries?limit=1", "", true)
	var page ct.DeliveryPage
	if err := json.Unmarshal(got.Body.Bytes(), &page); err != nil {
		t.Fatal(err)
	}
	if got.Code != 200 || len(page.Items) != 1 || page.Items[0].ID != "d2" || page.NextCursor == "" {
		t.Fatalf("page=%d %+v", got.Code, page)
	}
	got = triggerRouteCall(srv, "GET", base+"/"+sub.ID+"/deliveries?limit=1&cursor="+page.NextCursor, "", true)
	if got.Code != 200 || !strings.Contains(got.Body.String(), `"runId":"run-fixture"`) || strings.Contains(got.Body.String(), "d2") {
		t.Fatalf("next=%d %s", got.Code, got.Body)
	}
	for _, suffix := range []string{"?limit=51", "?limit=0", "?cursor=invalid"} {
		got := triggerRouteCall(srv, "GET", base+"/"+sub.ID+"/deliveries"+suffix, "", true)
		if got.Code != 400 {
			t.Errorf("invalid pagination=%d", got.Code)
		}
	}
	r := httptest.NewRequest("GET", base+"/"+sub.ID+"/deliveries", nil)
	r.Header.Set("Authorization", "Bearer synthetic-admin")
	r.Header.Set("X-Test-Actor", "actor-b")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	if w.Code != 404 {
		t.Fatalf("foreign actor receipts=%d", w.Code)
	}
}
func TestTriggerIngressACLAndBudget(t *testing.T) {
	srv, service, _, _ := triggerRouteFixture(t, true)
	triggerRouteCreate(t, service)
	_ = srv.TenantStore.Set("org-a", &tenant.OrgConfig{IPACL: &tenant.IPACLConfig{Enabled: true, Allow: []string{"203.0.113.0/24"}}})
	r := triggerSignedRequest("/v1/connectors/triggers/"+triggerRouteEndpointID, `{"id":"e1","type":"issue.created"}`)
	r.RemoteAddr = "198.51.100.1:1234"
	r.Header.Set("X-Forwarded-For", "203.0.113.1")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	if w.Code != 403 {
		t.Fatalf("org ACL bypass=%d %s", w.Code, w.Body)
	}
	var budget triggerIngressBudget
	now := time.Unix(100, 0)
	for range 20 {
		if !budget.allow("source", 20, now) {
			t.Fatal("early budget exhaustion")
		}
	}
	if budget.allow("source", 20, now) || !budget.allow("source", 20, now.Add(time.Second)) {
		t.Fatal("budget not bounded/reset")
	}
}
