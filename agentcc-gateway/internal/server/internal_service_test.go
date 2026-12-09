package server

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const identTestBearer = "ident-test-only-credential"
const identTestModel = "openai/gpt-6-sol"

type identHoldProbe struct {
	mu        sync.Mutex
	org       string
	workspace string
	held      bool
	funded    bool
	calls     int
}

func (p *identHoldProbe) Name() string  { return "internal-service-hold-probe" }
func (p *identHoldProbe) Priority() int { return 600 }
func (p *identHoldProbe) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.org = rc.Metadata["key_org_id"]
	p.workspace = rc.Metadata["key_workspace_id"]
	p.held = rc.Billing.Reserved
	p.funded = models.PlatformFunded(rc)
	p.calls++
	return pipeline.ResultContinue()
}
func (p *identHoldProbe) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func identGateway(t *testing.T, mutate func(*config.Config)) (*managedTestGateway, *identHoldProbe) {
	t.Helper()
	sum := sha256.Sum256([]byte(identTestBearer))
	t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256", hex.EncodeToString(sum[:]))
	t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256_NEXT", "")
	t.Setenv("AGENTCC_INTERNAL_SERVICE_ORG", "")
	authStage, probe := &keyAuth{}, &identHoldProbe{}
	g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{
		extraPlugins: []pipeline.Plugin{authStage, probe},
		configure: func(cfg *config.Config) {
			cfg.Security.InternalListenAddr = "127.0.0.1:0"
			if mutate != nil {
				mutate(cfg)
			}
		},
	})
	authStage.p = authplugin.New(g.srv.keyStore, g.srv.cfg.Auth.Enabled)
	if err := g.tenants.Set("org-named", managedOptIn()); err != nil {
		t.Fatal(err)
	}
	g.ledger.SetMicros("org-named", auth.USDToMicros(10))
	g.ledger.SetMicros("org-m", auth.USDToMicros(10))
	return g, probe
}

func identCall(handler http.Handler, org, mode string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(chatBody(identTestModel)))
	r.Header.Set("Idempotency-Key", nextInternalServiceTestKey())
	r.Header.Set("Authorization", "Bearer "+identTestBearer)
	r.Header.Set("X-Org-Id", org)
	r.Header.Set("X-Workspace-Id", "workspace-named")
	r.Header.Set("x-agentcc-billing-mode", mode)
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, r)
	return w
}

func TestInternalServiceNamedOrgIsHeldAndSettledExactlyOnce(t *testing.T) {
	g, probe := identGateway(t, nil)
	if g.srv.internalServer == nil {
		t.Fatal("internal listener was not wired")
	}
	w := identCall(g.srv.internalServer.Handler, "org-named", "managed")
	if w.Code != http.StatusOK {
		t.Fatalf("internal request: %d %s", w.Code, w.Body.String())
	}
	probe.mu.Lock()
	defer probe.mu.Unlock()
	if probe.calls != 1 || probe.org != "org-named" || probe.workspace != "workspace-named" || !probe.held || probe.funded {
		t.Fatalf("named org not held: calls=%d org=%q workspace=%q held=%v funded=%v", probe.calls, probe.org, probe.workspace, probe.held, probe.funded)
	}
	named, other := g.account(t, "org-named"), g.account(t, "org-m")
	if named.HeldMicros != 0 || named.SpentMicros <= 0 || len(g.outbox("org-named")) != 1 || other.HeldMicros != 0 || other.SpentMicros != 0 {
		t.Fatalf("wrong settlement: named=%+v other=%+v", named, other)
	}
	if g.outbox("org-named")[0]["request_id"] != w.Header().Get("x-agentcc-request-id") {
		t.Fatal("settlement is not keyed by the gateway request id")
	}
}

func TestInternalServiceFailuresNeverHoldOrDispatch(t *testing.T) {
	g, probe := identGateway(t, nil)
	if err := g.tenants.Set("org-disabled", &tenant.OrgConfig{}); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct{ org, mode string }{
		{"", "managed"}, {"org-missing", "managed"}, {"org-disabled", "managed"}, {"org-named", "byok"}, {"org-named", ""},
	} {
		w := identCall(g.srv.internalServer.Handler, tc.org, tc.mode)
		if w.Code != http.StatusForbidden {
			t.Fatalf("invalid identity returned %d", w.Code)
		}
	}
	probe.mu.Lock()
	defer probe.mu.Unlock()
	if probe.calls != 0 || g.managed.calls() != 0 || g.operator.calls() != 0 {
		t.Fatal("refused request reached credits or upstream")
	}
	for _, org := range []string{"org-named", "org-m"} {
		a := g.account(t, org)
		if a.HeldMicros != 0 || a.SpentMicros != 0 || len(g.outbox(org)) != 0 {
			t.Fatal("refused request changed a ledger")
		}
	}
}

func TestInternalServiceMainAndAdminRefuseEvenWithAuthOff(t *testing.T) {
	g, _ := identGateway(t, func(cfg *config.Config) { cfg.Auth.Enabled = false })
	for _, path := range []string{"/v1/chat/completions", "/-/config", "/healthz"} {
		r := httptest.NewRequest(http.MethodPost, path, strings.NewReader(chatBody(identTestModel)))
		r.Header.Set("Idempotency-Key", nextInternalServiceTestKey())
		r.Header.Set("Authorization", "Bearer "+identTestBearer)
		r.Header.Set("X-Org-Id", "org-named")
		r.Header.Set("x-agentcc-billing-mode", "managed")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, r)
		if w.Code != http.StatusUnauthorized {
			t.Fatalf("main/admin route %s returned %d", path, w.Code)
		}
	}
}

func TestInternalServiceEmptyAddressDisablesCredential(t *testing.T) {
	g, _ := identGateway(t, func(cfg *config.Config) { cfg.Security.InternalListenAddr = "" })
	if g.srv.internalServer != nil {
		t.Fatal("empty address created an internal listener")
	}
	if w := identCall(g.srv.httpServer.Handler, "org-named", "managed"); w.Code != http.StatusUnauthorized {
		t.Fatalf("disabled credential returned %d", w.Code)
	}
}

func TestInternalServiceOrdinaryKeyKeepsItsOrgAndWorkspace(t *testing.T) {
	g, probe := identGateway(t, nil)
	// A different X-Org-Id on an ordinary key is refused before anything is held or sent.
	forged := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(chatBody(identTestModel)))
	forged.Header.Set("Authorization", "Bearer "+managedOrgKey)
	forged.Header.Set("X-Org-Id", "org-named")
	fw := httptest.NewRecorder()
	g.srv.internalServer.Handler.ServeHTTP(fw, forged)
	if fw.Code != http.StatusForbidden || !strings.Contains(fw.Body.String(), "org_mismatch") || g.account(t, "org-named").SpentMicros != 0 {
		t.Fatalf("ordinary key with another org header: %d %s", fw.Code, fw.Body.String())
	}
	// A forged workspace header alone changes nothing: the key's own org and workspace are used.
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(chatBody(identTestModel)))
	r.Header.Set("Authorization", "Bearer "+managedOrgKey)
	r.Header.Set("X-Workspace-Id", "workspace-forged")
	w := httptest.NewRecorder()
	g.srv.internalServer.Handler.ServeHTTP(w, r)
	if w.Code != http.StatusOK {
		t.Fatalf("ordinary request returned %d %s", w.Code, w.Body.String())
	}
	probe.mu.Lock()
	defer probe.mu.Unlock()
	if probe.org != "org-m" || probe.workspace != "" || !probe.held || g.account(t, "org-named").SpentMicros != 0 {
		t.Fatal("ordinary key used header identity")
	}
}

func TestInternalServiceRuleSevenAndManagedOnlyBeforeHold(t *testing.T) {
	g, probe := identGateway(t, nil)
	org := managedOptIn()
	org.ManagedModels.DenyModels = []string{identTestModel}
	if err := g.tenants.Set("org-named", org); err != nil {
		t.Fatal(err)
	}
	if w := identCall(g.srv.internalServer.Handler, "org-named", "managed"); w.Code != http.StatusForbidden {
		t.Fatalf("managed policy refusal: %d %s", w.Code, w.Body.String())
	}
	if err := g.tenants.Set("org-named", managedOptIn()); err != nil {
		t.Fatal(err)
	}
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(chatBody("gpt-4o")))
	r.Header.Set("Idempotency-Key", nextInternalServiceTestKey())
	r.Header.Set("Authorization", "Bearer "+identTestBearer)
	r.Header.Set("X-Org-Id", "org-named")
	r.Header.Set("x-agentcc-billing-mode", "managed")
	w := httptest.NewRecorder()
	g.srv.internalServer.Handler.ServeHTTP(w, r)
	if w.Code < 400 {
		t.Fatal("managed-only identity reached a non-managed provider")
	}
	probe.mu.Lock()
	defer probe.mu.Unlock()
	if probe.calls != 0 || g.managed.calls() != 0 || g.operator.calls() != 0 || g.account(t, "org-named").SpentMicros != 0 {
		t.Fatal("policy refusal held or dispatched a request")
	}
}
