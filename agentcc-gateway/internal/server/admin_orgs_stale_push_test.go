package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/routebinding"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestSetOrgConfigSaysWhetherThePushWasApplied(t *testing.T) {
	for _, native := range []bool{false, true} {
		name := "plain store"
		if native {
			name = "store with a native runtime"
		}
		t.Run(name, func(t *testing.T) {
			store := tenant.NewStore()
			if native {
				gate, err := routebinding.NewGate()
				if err != nil {
					t.Fatal(err)
				}
				if err := store.BindNativeLifecycle(gate); err != nil {
					t.Fatal(err)
				}
			}
			h := NewOrgConfigHandlers(store, "admin-test-token", nil)
			for _, push := range []struct {
				meta string
				want bool
			}{
				{`{"version": 5, "pushed_at": "2026-12-15T02:05:00Z"}`, true},
				{`{"version": 4, "pushed_at": "2026-12-15T02:04:00Z"}`, false},
				{`{"version": 4, "pushed_at": "2026-12-15T02:06:00Z"}`, true},
			} {
				r := httptest.NewRequest(http.MethodPut, "/-/orgs/org/config?org_id=org", strings.NewReader(`{"meta": `+push.meta+`}`))
				r.Header.Set("Authorization", "Bearer admin-test-token")
				w := httptest.NewRecorder()
				h.SetOrgConfig(w, r)
				var answer struct {
					Status  string `json:"status"`
					Applied *bool  `json:"applied"`
				}
				if err := json.Unmarshal(w.Body.Bytes(), &answer); err != nil {
					t.Fatal(err)
				}
				if w.Code != http.StatusOK || answer.Status != "ok" || answer.Applied == nil || *answer.Applied != push.want {
					t.Fatalf("push of %s answered %d %s, want applied %t", push.meta, w.Code, w.Body.String(), push.want)
				}
			}
		})
	}
}
