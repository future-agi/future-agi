package eligibility

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// CheckOrgPolicy refuses what the org's provider lock and data policy refuse,
// with the engine's code and reason, and nothing that only another rule does.
func TestCheckOrgPolicyIsTheEnginesOrgRulesAlone(t *testing.T) {
	lock := &tenant.OrgConfig{Routing: &tenant.RoutingConfig{ProviderLock: &tenant.ProviderLockConfig{Enabled: true, DenyProviders: []string{"open*"}}}}
	attested := byokIn(withPolicy(tenant.DataPolicyConfig{ZDR: true, DataCollection: "deny", AllowedRegions: []string{"eu"}}))
	attested.ZDRAttested, attested.DataRegion = true, "eu-west-1"
	preview := byokIn(withPolicy(tenant.DataPolicyConfig{BlockPreviewInEnvs: []string{"prod"}}))
	preview.Entry, preview.Env = entry(), "prod"
	preview.Entry.Preview = true
	keyDenied := byokIn(nil)
	keyDenied.Key.AllowedModels = "other"
	modeDenied := byokIn(nil)
	modeDenied.ModeRestriction = models.BillingModeManaged
	for name, tc := range map[string]struct {
		in   Input
		code string
		// engine is the code of the whole engine where it differs.
		engine string
	}{
		"no_org":               {in: byokIn(nil)},
		"lock":                 {in: byokIn(lock), code: CodeOrgProviderDenied},
		"zdr":                  {in: byokIn(withPolicy(tenant.DataPolicyConfig{ZDR: true})), code: CodeDataPolicyZDR},
		"collection":           {in: byokIn(withPolicy(tenant.DataPolicyConfig{DataCollection: "deny"})), code: CodeDataPolicyCollection},
		"region":               {in: byokIn(withPolicy(tenant.DataPolicyConfig{AllowedRegions: []string{"eu"}})), code: CodeRegionNotAllowed},
		"preview":              {in: preview, code: CodePreviewBlocked},
		"attested":             {in: attested},
		"managed_zdr_endpoint": {in: managedIn(withPolicy(tenant.DataPolicyConfig{ZDR: true}), entry(ep("azure", 1e-6), ep("aws", 1e-6, zdr)))},
		"managed_no_zdr":       {in: managedIn(withPolicy(tenant.DataPolicyConfig{ZDR: true}), entry(ep("azure", 1e-6))), code: CodeDataPolicyZDR},
		"managed_region":       {in: managedIn(withPolicy(tenant.DataPolicyConfig{AllowedRegions: []string{"eu"}}), entry(ep("azure", 1e-6))), code: CodeRegionUnpinnable},
		"key_rule_only":        {in: keyDenied, engine: CodeKeyModelDenied},
		"mode_rule_only":       {in: modeDenied, engine: CodeBillingModeRestricted},
	} {
		t.Run(name, func(t *testing.T) {
			code, reason := CheckOrgPolicy(&tc.in)
			if code != tc.code {
				t.Fatalf("code %q (%s), want %q", code, reason, tc.code)
			}
			v := Check(&tc.in)
			if tc.engine != "" {
				if v.Code != tc.engine {
					t.Fatalf("engine code %q, want %q", v.Code, tc.engine)
				}
			} else if v.Code != code || v.Reason != reason {
				t.Errorf("%q %q, but the engine says %q %q", code, reason, v.Code, v.Reason)
			}
		})
	}
}
