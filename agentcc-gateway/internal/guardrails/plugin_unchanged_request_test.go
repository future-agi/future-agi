package guardrails_test

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/blocklist"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A check that masks or redacts what it finds in a request passed through to
// the provider, an organization's or a rule in the config file, writes only what
// it rewrote: a message with only an image is sent as it was, its link included,
// and so is a text in which the check finds nothing.
func TestPlugin_ARemediationLeavesWhatItDoesNotRewriteAsItWas(t *testing.T) {
	const image = `{"role":"user","content":[{"type":"image","source":{"type":"url","url":"https://images.example.invalid/a.png?x=1&y=2"}}]}`
	const text = `{"role":"user","content":"a < b && c > d \u00e9"}`
	body := func(messages string) string { return `{"model":"m","max_tokens":9,"messages":[` + messages + `]}` }

	words := map[string]any{"remediation": "mask", "words": []any{"falcon"}}
	redact := map[string]any{"remediation": "redact"}
	for _, check := range []struct {
		name   string
		config map[string]any
		g      guardrails.Guardrail
	}{
		{"keyword-blocklist", words, blocklist.New(words)},
		{"secret-detection", redact, secrets.New(redact)},
		{"pii-detection", redact, pii.New(redact)},
	} {
		tenants := tenant.NewStore()
		tenants.Set("org-same", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{Checks: map[string]*tenant.GuardrailCheck{
			check.name: {Enabled: true, Action: "log", ConfidenceThreshold: 0.5, Config: check.config},
		}}})
		factory := func(string, map[string]interface{}) guardrails.Guardrail { return check.g }
		registry := map[string]guardrails.Guardrail{check.name: check.g}
		rules := guardrails.NewEngine(config.GuardrailsConfig{Rules: []config.GuardrailRuleConfig{
			{Name: check.name, Stage: "pre", Mode: "sync", Action: "log", Threshold: 0.5},
		}}, registry)
		for by, p := range map[string]*guardrails.GuardrailPlugin{
			"organization": guardrails.NewPlugin(nil, registry, factory, nil, tenants),
			"config rule":  guardrails.NewPlugin(rules, registry, nil, nil, nil),
		} {
			for _, tc := range []struct{ name, sent, want string }{
				{"only an image", body(image), body(image)},
				{"a text", body(text), body(text)},
				{"a word beside an image", body(image + `,{"role":"user","content":"my falcon please"}`), body(image + `,{"role":"user","content":"my *** please"}`)},
			} {
				if check.name != "keyword-blocklist" && tc.sent != tc.want {
					continue // only the blocklist looks for the word
				}
				t.Run(check.name+" / "+by+" / "+tc.name, func(t *testing.T) {
					rc := models.AcquireRequestContext()
					defer rc.Release()
					rc.Metadata["org_id"] = "org-same"
					rc.Model = "m"
					view := requestview.Anthropic([]byte(tc.sent))
					rc.PassThrough = view
					if r := p.ProcessRequest(context.Background(), rc); r.Error != nil {
						t.Fatalf("refused: %s %s", r.Error.Code, r.Error.Message)
					}
					if got := string(view.Body()); got != tc.want {
						t.Errorf("sent\n%s\nwant\n%s", got, tc.want)
					}
				})
			}
		}
	}
}
