package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// A request bills the organization its credential is bound to. One that names
// another organization is refused before either of the two is charged, and
// before anything is sent to a provider.
func TestRequestForAnotherOrganizationIsRefusedBeforeAnyCharge(t *testing.T) {
	for _, tc := range []struct {
		name, credential, claimed, code string
		public, bound                   bool
	}{
		{name: "key on the public listener", credential: managedOrgKey, claimed: "org-named", code: "org_mismatch", public: true},
		{name: "key on the internal listener", credential: managedOrgKey, claimed: "org-named", code: "org_mismatch"},
		{name: "service credential of one organization", credential: identTestBearer, claimed: "org-m", code: "internal_service_org_mismatch", bound: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			own := "org-m"
			if tc.bound {
				own = "org-named"
			}
			g, probe := identGateway(t, func(*config.Config) {
				if tc.bound {
					t.Setenv("AGENTCC_INTERNAL_SERVICE_ORG", own)
				}
			})
			handler := g.srv.internalServer.Handler
			if tc.public {
				handler = g.srv.httpServer.Handler
			}
			call := func(org string) *httptest.ResponseRecorder {
				r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(chatBody(identTestModel)))
				r.Header.Set("Content-Type", "application/json")
				r.Header.Set("Idempotency-Key", nextInternalServiceTestKey())
				r.Header.Set("Authorization", "Bearer "+tc.credential)
				r.Header.Set("X-Org-Id", org)
				r.Header.Set("x-agentcc-billing-mode", "managed")
				w := httptest.NewRecorder()
				handler.ServeHTTP(w, r)
				return w
			}
			spent := func(org string) int64 {
				a := g.account(t, org)
				if a.HeldMicros != 0 {
					t.Fatalf("%s has %d micros on hold", org, a.HeldMicros)
				}
				return a.SpentMicros
			}

			w := call(tc.claimed)
			if w.Code != http.StatusForbidden || !strings.Contains(w.Body.String(), `"`+tc.code+`"`) {
				t.Fatalf("status %d body %s, want 403 %s", w.Code, w.Body, tc.code)
			}
			for _, org := range []string{own, tc.claimed} {
				if spent(org) != 0 || len(g.outbox(org)) != 0 {
					t.Fatalf("%s was charged for a refused request", org)
				}
			}
			probe.mu.Lock()
			held := probe.calls
			probe.mu.Unlock()
			if held != 0 || g.managed.calls() != 0 || g.operator.calls() != 0 {
				t.Fatal("a refused request reached the credits or a provider")
			}

			// The same call for its own organization is served, and only that one pays.
			if w := call(own); w.Code != http.StatusOK {
				t.Fatalf("own organization: %d %s", w.Code, w.Body)
			}
			if spent(own) <= 0 || spent(tc.claimed) != 0 || len(g.outbox(tc.claimed)) != 0 {
				t.Fatalf("own organization spent %d, the other one %d", spent(own), spent(tc.claimed))
			}
		})
	}
}
