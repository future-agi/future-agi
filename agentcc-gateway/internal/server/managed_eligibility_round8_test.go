package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// ELIG-012: an operator-only auto candidate must not make the alias precheck
// disagree with the authority-free probe when ordinary key auth is disabled.
func TestManagedEligibilityInternalListenerOmegaAliasAuthOffRefusalParity(t *testing.T) {
	for _, model := range []string{"omega-default", "omega/auto"} {
		t.Run(model, func(t *testing.T) {
			g, hold := identGateway(t, func(cfg *config.Config) { cfg.Auth.Enabled = false })
			if g.srv.cfg.Auth.Enabled || g.srv.handlers.keyStore != nil || g.srv.internalServer == nil {
				t.Fatal("fixture must use the internal listener with ordinary auth off and a nil key store")
			}
			org := managedOptIn()
			org.Routing = &tenant.RoutingConfig{
				Auto: &tenant.AutoRoutingConfig{Candidates: []string{"gpt-4o"}},
			}
			if len(org.Providers) != 0 || g.srv.handlers.omegaAliasTarget(org) != "" {
				t.Fatal("fixture must have no BYOK credentials or explicit alias target")
			}
			if err := g.tenants.Set("org-named", org); err != nil {
				t.Fatal(err)
			}
			installEligibilityRunBudget(g)

			probeSeen, serviceSeen := false, false
			g.srv.handlers.hookObserver = func(hook, _ string, rc *models.RequestContext) {
				if hook != hookApplyAgentContext || rc == nil {
					return
				}
				if rc.Flags.AdmissionDryRun != nil {
					probeSeen = true
					if rc.InternalService != nil || rc.Metadata["auth_type"] != "" || rc.Metadata["key_type"] != "" || rc.Metadata["authorization"] != "" {
						t.Fatal("eligibility probe retained caller authority")
					}
				} else {
					serviceSeen = true
					if rc.InternalService == nil || rc.InternalService.OrgID != "org-named" || rc.Metadata["auth_type"] != "internal_service" {
						t.Fatal("chat did not retain its authenticated service identity")
					}
				}
			}
			call := func(path, body string) *httptest.ResponseRecorder {
				r := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
				r.Header.Set("Authorization", "Bearer "+identTestBearer)
				r.Header.Set("X-Org-Id", "org-named")
				r.Header.Set("Idempotency-Key", eligibilityIdempotencyKey())
				r.Header.Set("x-agentcc-billing-mode", "managed")
				r.Header.Set("Content-Type", "application/json")
				w := httptest.NewRecorder()
				g.srv.internalServer.Handler.ServeHTTP(w, r)
				return w
			}

			before := g.account(t, "org-named")
			probe := call("/-/orgs/org-named/managed/eligibility", `{"models":["`+model+`"]}`)
			if probe.Code != http.StatusOK {
				t.Fatalf("eligibility = %d %s", probe.Code, probe.Body)
			}
			var doc managedEligibilityResponse
			if err := json.Unmarshal(probe.Body.Bytes(), &doc); err != nil {
				t.Fatal(err)
			}
			if !probeSeen || serviceSeen || len(doc.Eligible) != 0 || doc.Refused[model] != errOmegaDefaultUnroutable {
				t.Fatalf("probe must refuse the operator-only alias: %+v (probeSeen=%v serviceSeen=%v)", doc, probeSeen, serviceSeen)
			}

			chat := call("/v1/chat/completions", chatBody(model))
			if !serviceSeen || chat.Code != http.StatusBadRequest || eligibilityHTTPReason(t, chat) != doc.Refused[model] {
				t.Errorf("service admission disagrees with probe: chat=%d %s probe refusal=%q", chat.Code, chat.Body, doc.Refused[model])
			}
			hold.mu.Lock()
			holdCalls := hold.calls
			hold.mu.Unlock()
			if holdCalls != 0 || g.managed.calls() != 0 || g.operator.calls() != 0 || len(g.outbox("org-named")) != 0 || !reflect.DeepEqual(before, g.account(t, "org-named")) {
				t.Fatalf("refused alias reached execution or billing: hold=%d managed=%d operator=%d", holdCalls, g.managed.calls(), g.operator.calls())
			}
		})
	}
}
