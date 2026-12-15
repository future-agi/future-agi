package manifest

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestCheckRestDemoOriginsBlocksFixedSelfHostedAndVendorTestOrigins(t *testing.T) {
	blockedCases := []struct {
		name   string
		app    string
		origin string
		want   string
	}{
		{"jenkins fixed community host", "jenkins", "https://ci.jenkins.io", "ci.jenkins.io"},
		{"discourse fixed community host", "discourse", "https://meta.discourse.org", "meta.discourse.org"},
		{"coder fixed dev host", "coder-workspaces", "https://dev.coder.com", "dev.coder.com"},
		{"forgejo fixed codeberg host", "forgejo", "https://codeberg.org", "codeberg.org"},
		{"worldpay fixed try host", "worldpay", "https://try.access.worldpay.com", "try.access.worldpay.com"},
		{"generic vendor uat host", "acme-saas", "https://uat.api.acme-saas.com", "non-production"},
		{"generic vendor staging host", "acme-saas", "https://staging-api.acme-saas.com", "non-production"},
		{"self-hosted app without host selector", "gitea", "https://git.corp-example.io", "host_selector"},
	}

	for _, tc := range blockedCases {
		t.Run(tc.name, func(t *testing.T) {
			p := &Provider{
				App:  tc.app,
				ID:   "futureagi-rest",
				Kind: KindREST,
				path: "apps/" + tc.app + "/providers/futureagi-rest.yaml",
				Auth: Auth{
					CredentialParts: []CredentialPart{
						{In: "header", Name: "Authorization", Secret: true},
					},
				},
			}
			schema, _ := json.Marshal(map[string]any{
				"type":     "object",
				"x-origin": tc.origin,
			})
			tools := []Tool{{Name: "list_items", InputSchema: schema}}

			errs := checkRestDemoOrigins(p, tools)
			if len(errs) == 0 {
				t.Fatalf("expected error for %s (%s), got none", tc.app, tc.origin)
			}
			joined := ""
			for _, e := range errs {
				joined += e.Error() + "\n"
			}
			if !strings.Contains(joined, tc.want) {
				t.Fatalf("expected error containing %q, got:\n%s", tc.want, joined)
			}
		})
	}
}

func TestCheckRestDemoOriginsAllowsSelfHostedWithHostSelectorAndProductionSaaS(t *testing.T) {
	// Self-hosted app with explicit customer host_selector and non-blocked template origin passes.
	selfHostedOK := &Provider{
		App:  "jenkins",
		ID:   "futureagi-rest",
		Kind: KindREST,
		Auth: Auth{
			CredentialParts: []CredentialPart{
				{In: "header", Name: "Authorization", Secret: true},
				{In: "host", Name: "instance_host", Kind: "host_selector", Source: "customer", HostMatch: "self_hosted"},
			},
		},
	}
	schemaSelfHosted, _ := json.Marshal(map[string]any{
		"type":     "object",
		"x-origin": "https://your-jenkins.customer.invalid",
	})
	if errs := checkRestDemoOrigins(selfHostedOK, []Tool{{Name: "list_jobs", InputSchema: schemaSelfHosted}}); len(errs) != 0 {
		t.Fatalf("expected self-hosted provider with host_selector to pass, got: %v", errs)
	}

	// Standard production SaaS origin passes.
	saasOK := &Provider{
		App:  "worldpay",
		ID:   "futureagi-rest",
		Kind: KindREST,
		Auth: Auth{
			CredentialParts: []CredentialPart{
				{In: "header", Name: "Authorization", Secret: true},
			},
		},
	}
	schemaSaas, _ := json.Marshal(map[string]any{
		"type":     "object",
		"x-origin": "https://access.worldpay.com",
	})
	if errs := checkRestDemoOrigins(saasOK, []Tool{{Name: "create_payment", InputSchema: schemaSaas}}); len(errs) != 0 {
		t.Fatalf("expected production SaaS origin to pass, got: %v", errs)
	}
}

// A store, blog, BI or search cluster on the customer's own domain must be
// accepted, so the host selector of these self-hosted products cannot fall
// back to a vendor-domain allowlist.
func TestCheckRestDemoOriginsRequiresSelfHostedMatchForSelfManagedProducts(t *testing.T) {
	schema, _ := json.Marshal(map[string]any{"type": "object", "x-origin": "https://your-store.woocommerce.com"})
	tools := []Tool{{Name: "list_products", InputSchema: schema}}
	for _, app := range []string{"woocommerce", "ghost-cms", "metabase", "elasticsearch"} {
		t.Run(app, func(t *testing.T) {
			p := &Provider{
				App:  app,
				ID:   "futureagi-rest",
				Kind: KindREST,
				path: "apps/" + app + "/providers/futureagi-rest.yaml",
				Auth: Auth{
					CredentialParts: []CredentialPart{
						{In: "header", Name: "Authorization", Secret: true},
						{In: "header", Name: "X-Instance-URL", Source: "customer", Kind: "host_selector", Hosts: []string{"vendor.example"}, HostMatch: "subdomain"},
					},
				},
			}
			errs := checkRestDemoOrigins(p, tools)
			joined := ""
			for _, e := range errs {
				joined += e.Error() + "\n"
			}
			if !strings.Contains(joined, `want "self_hosted"`) {
				t.Fatalf("%s: a subdomain-only host selector must fail the lint, got:\n%s", app, joined)
			}

			p.Auth.CredentialParts[1].HostMatch = "self_hosted"
			if errs := checkRestDemoOrigins(p, tools); len(errs) != 0 {
				t.Fatalf("%s: a self_hosted host selector must pass, got %v", app, errs)
			}

			p.Auth.CredentialParts = p.Auth.CredentialParts[:1]
			if errs := checkRestDemoOrigins(p, tools); len(errs) == 0 {
				t.Fatalf("%s: a provider with no host selector must fail the lint", app)
			}
		})
	}
}
