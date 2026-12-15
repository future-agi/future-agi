package server

import (
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// TestAdminOrgConfigRefusesPushedBasicPassword: the Basic password is a
// catalog literal. A pushed secret, or one of its parts, that carries a
// basicPassword, basic_password or scheme is refused with a 400 and nothing
// is stored; the answer holds no value.
func TestAdminOrgConfigRefusesPushedBasicPassword(t *testing.T) {
	const value = "test-basic-key-not-real"
	for name, secret := range map[string]string{
		"on the secret":        `{"type":"api_key","header":"Authorization","value":"` + value + `","basicPassword":"Y"}`,
		"snake case":           `{"type":"api_key","header":"Authorization","value":"` + value + `","basic_password":"Y"}`,
		"scheme on the secret": `{"type":"api_key","header":"Authorization","value":"` + value + `","scheme":"basic"}`,
		"on a part":            `{"type":"api_key","in":"header","name":"X-A","value":"` + value + `","parts":[{"in":"header","name":"X-B","value":"v","basicPassword":"Y"}]}`,
	} {
		t.Run(name, func(t *testing.T) {
			store := tenant.NewStore()
			h := NewOrgConfigHandlers(store, "adm", nil)
			w := orgsCall(h.SetOrgConfig, "PUT", "/-/orgs/o1/config?org_id=o1", serverSecretConfig(secret))
			if w.Code != http.StatusBadRequest {
				t.Fatalf("status %d, want 400", w.Code)
			}
			if store.Get("o1") != nil {
				t.Fatal("a refused PUT was stored")
			}
			if strings.Contains(w.Body.String(), value) {
				t.Fatal("the answer holds the secret")
			}
		})
	}
}
