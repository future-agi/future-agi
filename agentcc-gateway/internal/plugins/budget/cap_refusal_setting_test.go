package budget

import (
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Daily caps that are on refuse requests for reasons that are no reached cap.
// Such a refusal names the setting and the way out.
func TestARefusalByDailyCapsThatAreOnNamesTheSetting(t *testing.T) {
	limit := 5.0
	daily := map[string]*tenant.AdmissionCapConfig{"key-1": {Limit: &limit}}
	complete := func() *tenant.OrgConfig {
		return &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{
			AdmissionCapsEnabled: true, Enabled: true, FailMode: "closed", NoMaxTokens: "clamp",
			PolicyRevision: 1, KeyIDs: daily,
		}}
	}
	for name, change := range map[string]func(*tenant.OrgConfig){
		"the settings caps need are missing": func(c *tenant.OrgConfig) { c.Budgets.FailMode, c.Budgets.NoMaxTokens = "", "" },
		"a key is bound to no agent": func(c *tenant.OrgConfig) {
			c.Budgets.Agents = map[string]*tenant.AdmissionCapConfig{"a": {Limit: &limit}}
		},
		"the state is not there": func(c *tenant.OrgConfig) { c.Budgets.PolicyRevision = 0 },
	} {
		t.Run(name, func(t *testing.T) {
			cfg := complete()
			change(cfg)
			_, err := ResolveAdmission(auth.Identity{OrgID: "org-1", KeyID: "key-1"}, cfg, time.Now().Add(time.Minute))
			if err == nil {
				t.Fatal("admitted")
			}
			if !strings.Contains(err.Message, "budgets.admission_caps_enabled") || !strings.Contains(err.Message, "turn them off") {
				t.Errorf("the refusal does not name the setting: %q", err.Message)
			}
		})
	}
	if _, err := ResolveAdmission(auth.Identity{OrgID: "org-1", KeyID: "key-1"}, complete(), time.Now().Add(time.Minute)); err != nil {
		t.Errorf("complete settings: %v", err)
	}
}
