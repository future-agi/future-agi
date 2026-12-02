package server

import (
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The control plane pushes warn_thresholds through the admin API, which
// decodes into the generated contract and refuses unknown fields. A list the
// contract does not declare would reject the org's whole config.
func TestAdminOrgConfigAcceptsBudgetWarnThresholds(t *testing.T) {
	const config = `{"budgets":{"enabled":true,"org_limit":100,"warn_threshold":0.8,"warn_thresholds":[0.8,0.95]}}`
	for _, bulk := range []bool{false, true} {
		name := "single"
		if bulk {
			name = "bulk"
		}
		t.Run(name, func(t *testing.T) {
			store := tenant.NewStore()
			h := NewOrgConfigHandlers(store, "synthetic-admin", nil)
			payload, method, path := config, http.MethodPut, "/-/orgs/org/config?org_id=org"
			if bulk {
				payload, method, path = `{"org":`+config+`}`, http.MethodPost, "/-/orgs/configs/bulk"
			}
			r := httptest.NewRequest(method, path, strings.NewReader(payload))
			r.Header.Set("Authorization", "Bearer synthetic-admin")
			w := httptest.NewRecorder()
			if bulk {
				h.BulkLoadOrgConfigs(w, r)
			} else {
				h.SetOrgConfig(w, r)
			}
			if w.Code != http.StatusOK {
				t.Fatalf("admin decode status=%d body=%s", w.Code, w.Body.String())
			}
			cfg := store.Get("org")
			if cfg == nil || cfg.Budgets == nil {
				t.Fatalf("budgets lost: %+v", cfg)
			}
			if got := cfg.Budgets.WarnThresholds; !reflect.DeepEqual(got, []float64{0.8, 0.95}) {
				t.Fatalf("warn_thresholds = %v, want [0.8 0.95]", got)
			}
			if got := cfg.Budgets.NormalizedWarnThresholds(); !reflect.DeepEqual(got, []float64{0.8, 0.95}) {
				t.Fatalf("normalized thresholds = %v, want [0.8 0.95]", got)
			}
		})
	}
}
