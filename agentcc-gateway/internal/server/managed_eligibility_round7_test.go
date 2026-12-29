package server

import (
	"context"
	"encoding/json"
	"fmt"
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

// The route-level helper seeds a customer identity. It must not silently run
// operator routing when the catalog-only fixture has ordinary auth disabled.
func TestManagedEligibilityChatRouteUsesOrgAdmission(t *testing.T) {
	g := newManagedEligibilityGateway(t, map[string]*tenant.OrgConfig{
		"org": {ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, DenyModels: []string{"vendor/denied"}}},
	})
	rc, err := managedEligibilityChatRoute(t, g.srv.handlers, "org", g.orgs.Get("org"), "vendor/allowed")
	if err != nil || !g.srv.handlers.orgProvidersOnly(context.Background(), rc) || rc.Metadata["billing_mode"] != billingManaged {
		t.Fatalf("route helper did not exercise org-scoped admission: mode=%q err=%v", rc.Metadata["billing_mode"], err)
	}
	_, err = managedEligibilityChatRoute(t, g.srv.handlers, "org", g.orgs.Get("org"), "vendor/denied")
	if err == nil || managedEligibilityAPIReason(err) != "managed_model_not_allowed" {
		t.Fatalf("route helper bypassed managed deny: %v", err)
	}
}

// Exercise explicit models through the real authenticated internal listener,
// including the production nil-key-store branch. No manually seeded identity
// or direct resolveRoute call can stand in for this service-dispatch proof.
func TestManagedEligibilityInternalListenerExplicitPolicyParity(t *testing.T) {
	for _, authEnabled := range []bool{true, false} {
		for _, tc := range []struct {
			name, model, policy, want string
		}{
			{"allowed", "vendor/allowed", `{}`, ""},
			{"deny wins", "vendor/denied", `{"managed_models":{"enabled":true,"allow_models":["vendor/*"],"deny_models":["vendor/denied"]}}`, "managed_model_not_allowed"},
			{"vendor deny", "x-ai/grok-4.6", `{"managed_models":{"enabled":true,"deny_vendors":["x-ai"]}}`, "managed_model_not_allowed"},
			{"allow miss", "openai/gpt-6-sol", `{"managed_models":{"enabled":true,"allow_models":["vendor/allowed"]}}`, "managed_model_not_allowed"},
			{"free disabled", "vendor/only:free", `{"managed_models":{"enabled":true,"allow_free":false}}`, "managed_model_not_allowed"},
			{"free default", "vendor/only:free", `{}`, ""},
			{"base deny covers variant", "vendor/only:free", `{"managed_models":{"enabled":true,"deny_models":["vendor/only"]}}`, "managed_model_not_allowed"},
			{"base allow excludes variant", "vendor/only:free", `{"managed_models":{"enabled":true,"allow_models":["vendor/only"]}}`, "managed_model_not_allowed"},
			{"disabled listing", "vendor/allowed", `{"providers":{"alpha":{"enabled":false,"api_key":"synthetic-org-credential","models":["vendor/allowed"]}},"routing":{"provider_lock":{"enabled":true,"deny_providers":["alpha"]}}}`, ""},
			{"uncredentialed listing", "vendor/allowed", `{"providers":{"alpha":{"enabled":true,"models":["vendor/allowed"]}},"routing":{"provider_lock":{"enabled":true,"deny_providers":["alpha"]}}}`, ""},
		} {
			t.Run(fmt.Sprintf("auth=%t/%s", authEnabled, tc.name), func(t *testing.T) {
				g, hold := identGateway(t, func(cfg *config.Config) { cfg.Auth.Enabled = authEnabled })
				if g.srv.internalServer == nil || (g.srv.handlers.keyStore != nil) != authEnabled {
					t.Fatal("fixture did not wire the requested internal-listener auth mode")
				}
				org := managedOptIn()
				if err := json.Unmarshal([]byte(tc.policy), org); err != nil {
					t.Fatal(err)
				}
				if err := g.tenants.Set("org-named", org); err != nil {
					t.Fatal(err)
				}
				g.srv.handlers.catalog.Put(&catalog.Snapshot{
					ProviderID: "openrouter", Source: catalog.OriginLive, CatalogSource: catalog.SourceOpenRouter,
					FetchedAt: time.Now(), Models: map[string]*catalog.Model{
						"vendor/allowed":   {Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6}},
						"vendor/denied":    {Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6}},
						"openai/gpt-6-sol": {Prices: catalog.Prices{Prompt: 5e-6, Completion: 25e-6}},
						"x-ai/grok-4.6":    {Prices: catalog.Prices{Prompt: 3e-6, Completion: 15e-6}},
						"vendor/only:free": {},
					},
				})
				if strings.HasSuffix(tc.model, ":free") {
					// Keep the upstream's usage cost consistent with the free card.
					zero := 0.0
					g.managed.reportedCost.Store(&zero)
				}
				installEligibilityRunBudget(g)
				probeJudged, serviceJudged := 0, 0
				g.srv.handlers.hookObserver = func(hook, _ string, rc *models.RequestContext) {
					if hook != hookCheckEligibility || rc == nil {
						return
					}
					if rc.Metadata["billing_mode"] != billingManaged {
						t.Fatal("explicit route reached the judge without managed billing")
					}
					if rc.Flags.AdmissionDryRun != nil {
						probeJudged++
						if rc.InternalService != nil || rc.Metadata["auth_type"] != "" || rc.Metadata["key_type"] != "" || rc.Metadata["authorization"] != "" {
							t.Fatal("probe retained caller authority")
						}
					} else {
						serviceJudged++
						if rc.InternalService == nil || rc.InternalService.OrgID != "org-named" || rc.Metadata["auth_type"] != "internal_service" || rc.Billing.ModeRestriction != models.BillingModeManaged {
							t.Fatal("chat did not pass authenticated service admission")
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
				read := call("/-/orgs/org-named/managed/eligibility", `{"models":["`+tc.model+`"]}`)
				if read.Code != http.StatusOK {
					t.Fatalf("eligibility = %d %s", read.Code, read.Body)
				}
				var doc managedEligibilityDoc
				if err := json.Unmarshal(read.Body.Bytes(), &doc); err != nil {
					t.Fatal(err)
				}
				if doc.Refused[tc.model] != tc.want || (len(doc.Eligible) == 1) != (tc.want == "") {
					t.Fatalf("eligibility = %+v, want %q", doc, tc.want)
				}
				hold.mu.Lock()
				holdCalls := hold.calls
				hold.mu.Unlock()
				// The probe may judge more than once: it re-probes each policy variant or
				// complexity tier it discovers. It must judge at least once and stay read-only.
				if after := g.account(t, "org-named"); probeJudged < 1 || serviceJudged != 0 || holdCalls != 0 || g.managed.calls() != 0 || g.operator.calls() != 0 || len(g.outbox("org-named")) != 0 || !reflect.DeepEqual(before, after) {
					t.Fatalf("probe skipped the model judge or performed execution or billing: probeJudged=%d serviceJudged=%d hold=%d managed=%d operator=%d outbox=%d accountSame=%v",
						probeJudged, serviceJudged, holdCalls, g.managed.calls(), g.operator.calls(), len(g.outbox("org-named")), reflect.DeepEqual(before, after))
				}

				chat := call("/v1/chat/completions", chatBody(tc.model))
				// The internal-service writer exposes only the APIError code and drops
				// error metadata, so a managed policy refusal reads model_not_permitted
				// on the service chat; the probe reports the specific reason.
				wantChat := tc.want
				if wantChat == "managed_model_not_allowed" {
					wantChat = "model_not_permitted"
				}
				if eligibilityHTTPReason(t, chat) != wantChat || (chat.Code == http.StatusOK) != (tc.want == "") || serviceJudged < 1 {
					t.Fatalf("service chat = %d %s, eligibility = %+v", chat.Code, chat.Body, doc)
				}
				if tc.want == "" {
					if g.managed.calls() != 1 || g.operator.calls() != 0 || g.managed.lastModel() != tc.model || chat.Header().Get("x-agentcc-billing-mode") != billingManaged {
						t.Fatal("eligible service chat did not dispatch on the managed route")
					}
				} else {
					hold.mu.Lock()
					holdCalls = hold.calls
					hold.mu.Unlock()
					if chat.Code != http.StatusForbidden || holdCalls != 0 || g.managed.calls() != 0 || g.operator.calls() != 0 || len(g.outbox("org-named")) != 0 || !reflect.DeepEqual(before, g.account(t, "org-named")) {
						t.Fatal("denied managed model reached execution or billing")
					}
				}
			})
		}
	}
}

func TestManagedEligibilityDryRunFixesFallbackRouteBeforeStopping(t *testing.T) {
	for _, routed := range []bool{false, true} {
		t.Run(fmt.Sprint(routed), func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Model = "openrouter/vendor/allowed"
			rc.Request = &models.ChatCompletionRequest{Model: "vendor/allowed"}
			rc.Flags.AdmissionDryRun = &models.AdmissionDryRun{}
			// No engine, registry, failover or provider: a dry run must stop before
			// it could touch any of them, but after fixing the request-local route.
			h := &Handlers{}
			if routed {
				h.fixFallbackRoute(rc)
				rc.Model = "later-model"
				rc.Request.Model = "later-upstream"
			}
			served, err := h.runNonStream(context.Background(), rc, nil, nil)
			if err != nil || served != nil || rc.Response != nil {
				t.Fatalf("dry run attempted execution: served=%v err=%v", served, err)
			}
			if route := rc.FallbackRoute(); !route.Routed() || route.Requested() != "openrouter/vendor/allowed" {
				t.Fatal("dispatch entry did not fix or preserve its original fallback route")
			}
		})
	}
}

func TestManagedEligibilityAdmissionResponseKeepsPrivateReason(t *testing.T) {
	for _, tc := range []struct{ name, body, want string }{
		{"reason", `{"error":{"code":"model_not_permitted","metadata":{"reason":"managed_model_not_allowed"}}}`, "managed_model_not_allowed"},
		{"code", `{"error":{"code":"call_cap_unenforceable"}}`, "call_cap_unenforceable"},
		{"empty reason", `{"error":{"code":"permission_denied","metadata":{"reason":""}}}`, "permission_denied"},
		{"null metadata", `{"error":{"code":"permission_denied","metadata":null}}`, "permission_denied"},
		{"missing code", `{"error":{"metadata":{"reason":"private"}}}`, "internal_error"},
		{"invalid reason", `{"error":{"code":"permission_denied","metadata":{"reason":5}}}`, "internal_error"},
		{"malformed", `{`, "internal_error"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := &admissionResponse{}
			if _, err := w.Write([]byte(tc.body)); err != nil {
				t.Fatal(err)
			}
			if got := w.reason(); got != tc.want {
				t.Fatalf("private refusal reason = %q, want %q", got, tc.want)
			}
		})
	}
}
