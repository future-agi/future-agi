package credtemplate_test

import (
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

// customerCatalog holds providers whose record declares customer-set parts:
// a non-secret part whose value each customer sets (an organization ID or a
// workspace slug), not a constant the catalog carries.
var customerCatalog = fakeCatalog{
	// Axiom: a bearer token and the customer's organization ID.
	"axiom/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Authorization", Prefix: "Bearer ", Secret: true},
		{In: credtemplate.InHeader, Name: "x-axiom-org-id", Customer: true},
	}},
	// dbt Cloud: a bearer token and three customer-set IDs.
	"dbt-cloud/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Authorization", Prefix: "Bearer ", Secret: true},
		{In: credtemplate.InHeader, Name: "x-dbt-prod-environment-id", Customer: true},
		{In: credtemplate.InHeader, Name: "x-dbt-dev-environment-id", Customer: true},
		{In: credtemplate.InHeader, Name: "x-dbt-user-id", Customer: true},
	}},
	// A customer-set part beside a constant one.
	"mix/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "X-Key", Secret: true},
		{In: credtemplate.InHeader, Name: "X-Scope", Value: "read"},
		{In: credtemplate.InHeader, Name: "X-Workspace", Customer: true},
	}},
	// A customer-set part declared with a prefix, which nothing fills.
	"prefixed/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Authorization", Prefix: "Bearer ", Secret: true},
		{In: credtemplate.InHeader, Name: "x-org-id", Prefix: "Org ", Customer: true},
	}},
	// A provider with no customer-set part.
	"plain/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Authorization", Prefix: "Bearer ", Secret: true},
	}},
	// A customer-set part that is not a header.
	"query/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InQuery, Name: "key", Secret: true},
		{In: credtemplate.InQuery, Name: "workspace", Customer: true},
	}},
}

const (
	axiomKeyValue = "axiom-test-value"
	axiomOrgValue = "acme-org-7f3a"
)

var axiomBearer = credtemplate.Secret{Type: "bearer", Header: "Authorization", Value: axiomKeyValue}

// TestCustomerPartFilled: the gateway fills each customer-set part from the
// server's part_values and sends it on every request, beside the key.
func TestCustomerPartFilled(t *testing.T) {
	t.Run("Axiom: the organization ID beside the bearer key", func(t *testing.T) {
		srv, rec := serve(t, http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
		tpl, err := credtemplate.ForCatalogServer(srv.URL+"/mcp", axiomBearer, customerCatalog, "axiom/api-key@1.0.0",
			map[string]string{"x-axiom-org-id": axiomOrgValue})
		if err != nil {
			t.Fatal(err)
		}
		get(t, tpl.RoundTripper(http.DefaultTransport), srv.URL+"/mcp")
		h := rec.all()[0].header
		if h.Get("Authorization") != "Bearer "+axiomKeyValue || h.Get("X-Axiom-Org-Id") != axiomOrgValue {
			t.Fatalf("the request carried authorization %t and org id %q", h.Get("Authorization") != "", h.Get("X-Axiom-Org-Id"))
		}
		if got := strings.Join(tpl.HeaderNames(), ","); got != "Authorization,X-Axiom-Org-Id" {
			t.Fatalf("HeaderNames() = %s", got)
		}
	})

	t.Run("dbt Cloud: three customer-set IDs", func(t *testing.T) {
		srv, rec := serve(t, http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
		values := map[string]string{"x-dbt-prod-environment-id": "1001", "x-dbt-dev-environment-id": "1002", "x-dbt-user-id": "77"}
		tpl, err := credtemplate.ForCatalogServer(srv.URL+"/mcp", axiomBearer, customerCatalog, "dbt-cloud/api-key@1.0.0", values)
		if err != nil {
			t.Fatal(err)
		}
		get(t, tpl.RoundTripper(http.DefaultTransport), srv.URL+"/mcp")
		h := rec.all()[0].header
		if h.Get("X-Dbt-Prod-Environment-Id") != "1001" || h.Get("X-Dbt-Dev-Environment-Id") != "1002" || h.Get("X-Dbt-User-Id") != "77" {
			t.Fatalf("the request carried %v", h)
		}
	})

	t.Run("beside a constant part, in declared order", func(t *testing.T) {
		srv, rec := serve(t, http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
		tpl, err := credtemplate.ForCatalogServer(srv.URL+"/mcp",
			credtemplate.Secret{Type: "api_key", In: "header", Name: "X-Key", Value: "k-test-1"}, customerCatalog, "mix/api-key@1.0.0",
			map[string]string{"X-Workspace": "ws-1"})
		if err != nil {
			t.Fatal(err)
		}
		get(t, tpl.RoundTripper(http.DefaultTransport), srv.URL+"/mcp")
		h := rec.all()[0].header
		if h.Get("X-Scope") != "read" || h.Get("X-Workspace") != "ws-1" {
			t.Fatalf("the request carried scope %q workspace %q", h.Get("X-Scope"), h.Get("X-Workspace"))
		}
	})

	t.Run("a query part is filled as one", func(t *testing.T) {
		srv, rec := serve(t, http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
		tpl, err := credtemplate.ForCatalogServer(srv.URL+"/mcp",
			credtemplate.Secret{Type: "api_key", In: "query", Name: "key", Value: "k-test-1"}, customerCatalog, "query/api-key@1.0.0",
			map[string]string{"workspace": "ws-1"})
		if err != nil {
			t.Fatal(err)
		}
		get(t, tpl.RoundTripper(http.DefaultTransport), srv.URL+"/mcp")
		if q := rec.all()[0].rawQuery; q != "key=k-test-1&workspace=ws-1" {
			t.Fatalf("query %q", q)
		}
	})

	t.Run("a request can never set or override one", func(t *testing.T) {
		srv, rec := serve(t, http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
		tpl, err := credtemplate.ForCatalogServer(srv.URL+"/mcp", axiomBearer, customerCatalog, "axiom/api-key@1.0.0",
			map[string]string{"x-axiom-org-id": axiomOrgValue})
		if err != nil {
			t.Fatal(err)
		}
		req, err := http.NewRequest(http.MethodGet, srv.URL+"/mcp", nil)
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("X-Axiom-Org-Id", "another-org")
		if _, err := tpl.RoundTripper(http.DefaultTransport).RoundTrip(req); err != nil {
			t.Fatal(err)
		}
		if got := rec.all()[0].header.Values("X-Axiom-Org-Id"); len(got) != 1 || got[0] != axiomOrgValue {
			t.Fatalf("the upstream saw org ids %q, want only the server's own", got)
		}
	})

	t.Run("the value is scrubbed like a secret, never left in text", func(t *testing.T) {
		tpl, err := credtemplate.ForCatalogServer("https://h.example.com/mcp", axiomBearer, customerCatalog, "axiom/api-key@1.0.0",
			map[string]string{"x-axiom-org-id": axiomOrgValue})
		if err != nil {
			t.Fatal(err)
		}
		if got := tpl.Scrub("org " + axiomOrgValue + " key " + axiomKeyValue); strings.Contains(got, axiomOrgValue) || strings.Contains(got, axiomKeyValue) {
			t.Fatalf("Scrub left a value: %q", got)
		}
	})

	t.Run("a provider with no customer part takes nil part_values", func(t *testing.T) {
		if _, err := credtemplate.ForCatalogServer("https://h.example.com/mcp", credtemplate.Secret{Type: "bearer", Value: "st-1"},
			testCatalog, "stripe/stripe-mcp@1.0.0", nil); err != nil {
			t.Fatal(err)
		}
	})
}

// TestCustomerPartRefusals: a customer-set part the gateway cannot fill
// exactly as stated is refused, naming the part and never its value; nothing
// is sent without it (fail closed).
func TestCustomerPartRefusals(t *testing.T) {
	good := map[string]string{"x-axiom-org-id": axiomOrgValue}
	long := strings.Repeat("a", 254)
	for _, tc := range []struct {
		name   string
		ref    string
		sec    credtemplate.Secret
		values map[string]string
		field  string
		// secretValue is the one value the error must not carry.
		secretValue string
	}{
		{"no part_values at all", "axiom/api-key@1.0.0", axiomBearer, nil, "part_values", ""},
		{"an empty part_values", "axiom/api-key@1.0.0", axiomBearer, map[string]string{}, "part_values", ""},
		{"a part left out (dbt Cloud with two of three)", "dbt-cloud/api-key@1.0.0", axiomBearer,
			map[string]string{"x-dbt-prod-environment-id": "1001", "x-dbt-dev-environment-id": "1002"}, "part_values", ""},
		{"a name the provider does not declare", "axiom/api-key@1.0.0", axiomBearer,
			map[string]string{"x-axiom-org-id": axiomOrgValue, "x-extra": "extra-test-value"}, "part_values", "extra-test-value"},
		{"the secret part named as a customer part", "axiom/api-key@1.0.0", axiomBearer,
			map[string]string{"x-axiom-org-id": axiomOrgValue, "Authorization": "forged-test-value"}, "part_values", "forged-test-value"},
		{"a constant part named as a customer part", "mix/api-key@1.0.0",
			credtemplate.Secret{Type: "api_key", In: "header", Name: "X-Key", Value: "k-test-1"},
			map[string]string{"X-Workspace": "ws-1", "X-Scope": "write-test-value"}, "part_values", "write-test-value"},
		{"a provider with no customer part", "plain/api-key@1.0.0", credtemplate.Secret{Type: "bearer", Value: "st-1"},
			map[string]string{"x-axiom-org-id": axiomOrgValue}, "part_values", axiomOrgValue},
		{"an empty value", "axiom/api-key@1.0.0", axiomBearer, map[string]string{"x-axiom-org-id": ""}, "part_values", ""},
		{"a value with a space", "axiom/api-key@1.0.0", axiomBearer, map[string]string{"x-axiom-org-id": "acme org"}, "part_values", "acme org"},
		{"a value with a control character", "axiom/api-key@1.0.0", axiomBearer, map[string]string{"x-axiom-org-id": "acme\r\nX-Evil: 1"}, "part_values", "X-Evil"},
		{"a value that is not ASCII", "axiom/api-key@1.0.0", axiomBearer, map[string]string{"x-axiom-org-id": "acmé-org"}, "part_values", "acmé-org"},
		{"a value over 253 characters", "axiom/api-key@1.0.0", axiomBearer, map[string]string{"x-axiom-org-id": long}, "part_values", long},
		{"a customer part pushed with the key", "axiom/api-key@1.0.0",
			credtemplate.Secret{Type: "bearer", Header: "Authorization", Value: axiomKeyValue,
				Parts: []credtemplate.SecretPart{{In: "header", Name: "x-axiom-org-id", Value: "pushed-test-value"}}},
			good, "parts[0].name", "pushed-test-value"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := credtemplate.ForCatalogServer("https://h.example.com/mcp", tc.sec, customerCatalog, tc.ref, tc.values)
			var ce *credtemplate.Error
			if !errors.As(err, &ce) || ce.Field != tc.field {
				t.Fatalf("err %v, want a *credtemplate.Error on %q", err, tc.field)
			}
			for _, v := range []string{tc.secretValue, axiomKeyValue} {
				if v != "" && strings.Contains(err.Error(), v) {
					t.Fatalf("the error carries a value: %v", err)
				}
			}
		})
	}

	t.Run("a refusal names the part, never a value", func(t *testing.T) {
		_, err := credtemplate.ForCatalogServer("https://h.example.com/mcp", axiomBearer, customerCatalog, "axiom/api-key@1.0.0", nil)
		var ce *credtemplate.Error
		if !errors.As(err, &ce) || !strings.Contains(ce.Reason, "x-axiom-org-id") {
			t.Fatalf("err %v, want the part's name in the reason", err)
		}
	})

	t.Run("ForCatalogSecret has no part_values, so it refuses a customer part", func(t *testing.T) {
		_, err := credtemplate.ForCatalogSecret("https://h.example.com/mcp", axiomBearer, customerCatalog, "axiom/api-key@1.0.0")
		var ce *credtemplate.Error
		if !errors.As(err, &ce) || ce.Field != "part_values" {
			t.Fatalf("err %v, want a refusal on part_values", err)
		}
	})

	t.Run("a customer-set part declared with a prefix is refused", func(t *testing.T) {
		_, err := credtemplate.ForCatalogServer("https://h.example.com/mcp", axiomBearer, customerCatalog, "prefixed/api-key@1.0.0",
			map[string]string{"x-org-id": axiomOrgValue})
		var ce *credtemplate.Error
		if !errors.As(err, &ce) || ce.Field != "catalog_ref" {
			t.Fatalf("err %v, want a refusal on catalog_ref", err)
		}
	})

	t.Run("a non-secret part with no value and no source is still refused", func(t *testing.T) {
		_, err := credtemplate.ForCatalogServer("https://h.example.com/mcp",
			credtemplate.Secret{Type: "api_key", In: "header", Name: "Close-API-Key", Value: "close-test-value"},
			testCatalog, "close/close-novalue@1.0.0", nil)
		var ce *credtemplate.Error
		if !errors.As(err, &ce) || ce.Field != "catalog_ref" {
			t.Fatalf("err %v, want a refusal on catalog_ref", err)
		}
	})
}
