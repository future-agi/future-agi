package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// ELIG-011: the internal listener remains authenticated when ordinary key auth
// is off. Its identity must not leak into the model-only probe, but that probe
// must still judge managed auto candidates before ranking them.
func TestManagedEligibilityInternalListenerAutoAuthOffParity(t *testing.T) {
	const allowed, denied = "vendor/allowed", "vendor/denied"
	for _, scenario := range []string{"cheaper denied candidate", "ZDR catalog endpoint"} {
		for _, model := range []string{"auto", "omega-default", "omega/auto"} {
			t.Run(scenario+"/"+model, func(t *testing.T) {
				g, hold := identGateway(t, func(cfg *config.Config) { cfg.Auth.Enabled = false })
				if g.srv.cfg.Auth.Enabled || g.srv.handlers.keyStore != nil || g.srv.internalServer == nil {
					t.Fatal("fixture must use the internal listener with ordinary auth off and a nil key store")
				}
				org := managedOptIn()
				org.Routing = &tenant.RoutingConfig{
					Auto: &tenant.AutoRoutingConfig{Preference: "cost", Candidates: []string{denied, allowed}},
				}
				entries := map[string]*catalog.Model{
					allowed: eligModel(allowed, 5e-6),
					denied:  eligModel(denied, 1e-6),
				}
				if scenario == "cheaper denied candidate" {
					org.ManagedModels.DenyModels = []string{denied}
				} else {
					org.Routing.Auto.Candidates = []string{allowed}
					org.Routing.DataPolicy = &tenant.DataPolicyConfig{ZDR: true}
					entries = map[string]*catalog.Model{
						allowed: eligModel(allowed, 5e-6, orEndpoint(allowed, "openai", 5e-6, zdrEndpoint)),
					}
				}
				if orgHasCredentials(org, "openrouter") {
					t.Fatal("fixture must not supply BYOK credentials or provider ZDR attestation")
				}
				if err := g.tenants.Set("org-named", org); err != nil {
					t.Fatal(err)
				}
				g.srv.handlers.catalog.Put(&catalog.Snapshot{
					ProviderID: "openrouter", Source: catalog.OriginLive, CatalogSource: catalog.SourceOpenRouter,
					FetchedAt: time.Now(), Models: entries,
				})
				installEligibilityRunBudget(g)

				probeJudged, serviceJudged := 0, 0
				g.srv.handlers.hookObserver = func(hook, _ string, rc *models.RequestContext) {
					if hook != hookCheckEligibility || rc == nil {
						return
					}
					if rc.Flags.AdmissionDryRun != nil {
						probeJudged++
						if rc.InternalService != nil || rc.Metadata["auth_type"] != "" || rc.Metadata["key_type"] != "" || rc.Metadata["authorization"] != "" {
							t.Fatal("eligibility probe retained caller identity")
						}
					} else {
						serviceJudged++
						if rc.InternalService == nil || rc.Metadata["auth_type"] != "internal_service" {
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
				w := call("/-/orgs/org-named/managed/eligibility", `{"models":["`+model+`"]}`)
				if w.Code != http.StatusOK {
					t.Fatalf("eligibility read = %d %s", w.Code, w.Body)
				}
				var doc managedEligibilityResponse
				if err := json.Unmarshal(w.Body.Bytes(), &doc); err != nil {
					t.Fatal(err)
				}
				probeEligible := reflect.DeepEqual(doc.Eligible, []string{model}) && len(doc.Refused) == 0
				if !probeEligible {
					// Keep going so the pre-fix failure also proves the real service
					// chat succeeds, rather than mistaking a broken fixture for RED.
					t.Errorf("managed auto probe should be eligible: %+v", doc)
				}
				hold.mu.Lock()
				holdCalls := hold.calls
				hold.mu.Unlock()
				if probeJudged == 0 || serviceJudged != 0 || holdCalls != 0 || g.managed.calls() != 0 || g.operator.calls() != 0 || len(g.outbox("org-named")) != 0 || !reflect.DeepEqual(before, g.account(t, "org-named")) {
					t.Fatal("probe skipped admission or performed execution, billing or settlement")
				}

				chat := call("/v1/chat/completions", chatBody(model))
				chatEligible := chat.Code == http.StatusOK
				if chatEligible != probeEligible || eligibilityHTTPReason(t, chat) != doc.Refused[model] {
					t.Errorf("service admission disagrees with probe: chat=%d %s probe=%+v", chat.Code, chat.Body, doc)
				}
				if !chatEligible || serviceJudged == 0 || g.managed.calls() != 1 || g.operator.calls() != 0 || g.managed.lastModel() != allowed || chat.Header().Get("x-agentcc-auto-model") != allowed {
					t.Fatalf("service auto must dispatch only the allowed model: status=%d body=%s model=%q", chat.Code, chat.Body, g.managed.lastModel())
				}
				if scenario == "ZDR catalog endpoint" {
					g.managed.mu.Lock()
					prefs := append(json.RawMessage(nil), g.managed.providerPrefs[0]...)
					g.managed.mu.Unlock()
					var pinned struct {
						ZDR            bool     `json:"zdr"`
						DataCollection string   `json:"data_collection"`
						Only           []string `json:"only"`
					}
					if err := json.Unmarshal(prefs, &pinned); err != nil {
						t.Fatal(err)
					}
					if !pinned.ZDR || pinned.DataCollection != "deny" || !reflect.DeepEqual(pinned.Only, []string{"openai"}) {
						t.Fatalf("service chat did not pin the ZDR catalog endpoint: %s", prefs)
					}
				}
			})
		}
	}
}
