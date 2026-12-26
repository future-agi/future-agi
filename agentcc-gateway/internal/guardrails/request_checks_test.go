package guardrails

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// remediatingCheck is a check that rewrites what it reads when its action is redact.
type remediatingCheck struct{ *mockGuardrail }

func (remediatingCheck) MutatesInput() bool { return false }

// maskingCheck rewrites what it reads whatever its action is, as pii-detection does with
// a remediation of its own.
type maskingCheck struct{ remediatingCheck }

func (maskingCheck) MutatesInput() bool    { return true }
func (maskingCheck) RewritesRequest() bool { return true }

// What the checks of a caller do with its requests: the rules of the config file, its
// organization's checks and the policies of its key.
func TestChecksOnRequests(t *testing.T) {
	check := func(action string) map[string]*tenant.GuardrailCheck {
		return map[string]*tenant.GuardrailCheck{"rule": {Enabled: true, Action: action}}
	}
	keyPolicy := func(action, mode string) *tenant.GuardrailConfig {
		return &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{{ID: "p", Mode: mode, KeyIDs: []string{"key-1"}, Checks: check(action)}}}
	}
	for name, c := range map[string]struct {
		rule          string // the action of a rule in the config file
		stage         Stage
		masks         bool // the check has a remediation of its own
		org           *tenant.GuardrailConfig
		key           string
		read, rewrite bool
	}{
		"no checks":                       {},
		"a rule that blocks":              {rule: "block", read: true},
		"a rule that redacts":             {rule: "redact", read: true, rewrite: true},
		"an organization's check":         {org: &tenant.GuardrailConfig{Checks: check("block")}, read: true},
		"one that redacts":                {org: &tenant.GuardrailConfig{Checks: check("redact")}, read: true, rewrite: true},
		"one that is off":                 {org: &tenant.GuardrailConfig{Checks: map[string]*tenant.GuardrailCheck{"rule": {Action: "redact"}}}},
		"one on answers":                  {stage: StagePost, org: &tenant.GuardrailConfig{Checks: check("block")}},
		"a key policy":                    {org: keyPolicy("block", ""), read: true},
		"a key policy that redacts":       {org: keyPolicy("redact", ""), read: true, rewrite: true},
		"a key policy that only monitors": {org: keyPolicy("redact", "monitor"), read: true},
		"one whose check masks":           {masks: true, org: &tenant.GuardrailConfig{Checks: check("log")}, read: true, rewrite: true},
		"a key policy whose check masks":  {masks: true, org: keyPolicy("log", ""), read: true, rewrite: true},
		"one that only monitors":          {masks: true, org: keyPolicy("log", "monitor"), read: true},
		"another key's policy":            {org: keyPolicy("redact", ""), key: "key-2"},
	} {
		t.Run(name, func(t *testing.T) {
			if c.key == "" {
				c.key = "key-1"
			}
			rule := remediatingCheck{&mockGuardrail{name: "rule", stage: c.stage, result: &CheckResult{Pass: true}}}
			registry := map[string]Guardrail{"rule": rule}
			if c.masks {
				registry["rule"] = maskingCheck{rule}
			}
			cfg := config.GuardrailsConfig{Enabled: true}
			if c.rule != "" {
				cfg.Rules = []config.GuardrailRuleConfig{{Name: "rule", Stage: "pre", Mode: "sync", Action: c.rule}}
			}
			tenants := tenant.NewStore()
			tenants.Set("org-1", &tenant.OrgConfig{Guardrails: c.org})
			p := NewPlugin(NewEngine(cfg, registry), registry, nil, policy.NewStore(), tenants)
			if read, rewrite := p.ChecksOnRequests(t.Context(), "org-1", c.key); read != c.read || rewrite != c.rewrite {
				t.Errorf("reads %v and rewrites %v, want %v and %v", read, rewrite, c.read, c.rewrite)
			}
		})
	}
}
