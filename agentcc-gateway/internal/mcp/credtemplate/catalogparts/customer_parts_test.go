package catalogparts_test

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

// repoCatalog is agentcc-gateway/catalog/connectors, from this package.
const repoCatalog = "../../../../catalog/connectors"

// TestHostSelectorsOfTheRepoRecords: Weaviate's cluster URL and Saleor's API
// URL are customer-set host selectors on the vendor's own domain, and Saleor's
// token is the only secret part it declares.
func TestHostSelectorsOfTheRepoRecords(t *testing.T) {
	cat := load(t, repoCatalog)
	for _, tc := range []struct {
		app, part, host string
		secrets         int
	}{
		{"weaviate", "X-Weaviate-Cluster-Url", "weaviate.cloud", 1},
		{"saleor", "X-Saleor-API-URL", "saleor.cloud", 1},
	} {
		_, parts, ok := cat.CredentialParts(tc.app, "api-key")
		if !ok {
			t.Fatalf("%s/api-key is not in the catalog", tc.app)
		}
		secrets, found := 0, false
		for _, p := range parts {
			if p.Secret {
				secrets++
			}
			if p.Name != tc.part {
				continue
			}
			found = true
			if p.Secret || !p.Customer || p.Host == nil || p.Value != "" || len(p.Host.Hosts) != 1 || p.Host.Hosts[0] != tc.host || len(p.Host.Ports) != 0 {
				t.Errorf("%s: %+v, want a customer-set host selector on %s with no port", tc.app, p, tc.host)
			}
		}
		if !found || secrets != tc.secrets {
			t.Errorf("%s: found %t, %d secret part(s), want the part and %d secret", tc.app, found, secrets, tc.secrets)
		}
	}
}

// TestCustomerPartsOfTheRepoRecords: the three records whose non-secret
// parts each customer sets (Axiom's organization ID, dbt Cloud's three IDs,
// Plane's workspace slug) declare them `source: customer`, and the adapter
// reads them as customer-set parts: no value, never secret.
func TestCustomerPartsOfTheRepoRecords(t *testing.T) {
	cat := load(t, repoCatalog)
	for _, tc := range []struct {
		app      string
		customer []string
	}{
		{"axiom", []string{"x-axiom-org-id"}},
		{"dbt-cloud", []string{"x-dbt-prod-environment-id", "x-dbt-dev-environment-id", "x-dbt-user-id"}},
		{"plane", []string{"x-workspace-slug"}},
	} {
		_, parts, ok := cat.CredentialParts(tc.app, "api-key")
		if !ok {
			t.Fatalf("%s/api-key is not in the catalog", tc.app)
		}
		var got []string
		for _, p := range parts {
			if p.Customer {
				if p.Secret || p.Value != "" || p.In != credtemplate.InHeader {
					t.Errorf("%s: customer part %+v is secret, has a value or is not a header", tc.app, p)
				}
				got = append(got, p.Name)
			}
		}
		if len(got) != len(tc.customer) {
			t.Fatalf("%s: customer parts %v, want %v", tc.app, got, tc.customer)
		}
		for i := range got {
			if got[i] != tc.customer[i] {
				t.Fatalf("%s: customer parts %v, want %v", tc.app, got, tc.customer)
			}
		}
	}
}
