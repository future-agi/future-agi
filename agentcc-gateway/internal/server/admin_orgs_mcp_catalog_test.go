package server

import (
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The admin PUT and the bulk load apply
// the credential rules that need the connector catalog, as the MCP pool does
// (credtemplate.ForCatalogSecret). A catalog_ref server whose shared secret
// the pool would refuse (no catalog loaded, a declared secret part missing, an undeclared or
// constant part pushed) is 400 mcp_credential_placement_unsupported naming
// the field, and nothing is stored, so it never freezes the org's MCP config
// at last-known-good. One whose app has left the catalog, or is in it at another
// major version, is left out, as the pool leaves it out
// (TestAPushWithAnAppThatIsGoneCounts).

const catalogPlacementValue = "test-catalog-placement-value-not-real"

func closeCatalogServer(ref, secret string) string {
	return `{"mcp":{"enabled":true,"servers":{"close":{"url":"https://mcp.close.example.com/mcp","catalog_ref":"` + ref + `",` +
		`"credential":{"mode":"shared","credential_id":"cred_c","state":"active","secret":` + secret + `}}}}}`
}

const closeKeyOnly = `{"type":"api_key","in":"header","name":"Close-API-Key","value":"` + catalogPlacementValue + `"}`

func TestAdminOrgConfigRefusesCatalogRefWithNoCatalog(t *testing.T) {
	store := tenant.NewStore()
	h := NewOrgConfigHandlers(store, "adm", nil)
	w := orgsCall(h.SetOrgConfig, "PUT", "/-/orgs/o1/config?org_id=o1", closeCatalogServer("close/api-key@1.0.0", closeKeyOnly))
	assertPlacementRefused(t, w.Code, w.Body.Bytes(), "mcp.servers.close.catalog_ref", catalogPlacementValue)
	if store.Get("o1") != nil {
		t.Fatal("a refused PUT was stored")
	}

	// A catalog server with no shared secret (per-user, or none) needs no
	// catalog at the PUT, as it needs none in the pool.
	perUser := `{"mcp":{"enabled":true,"servers":{"gmail":{"url":"https://connectors.example.com/gmail/mcp",` +
		`"catalog_ref":"gmail/futureagi-rest@1.2.0","credential":{"mode":"per_user"}}}}}`
	if w := orgsCall(h.SetOrgConfig, "PUT", "/-/orgs/o1/config?org_id=o1", perUser); w.Code != http.StatusOK {
		t.Fatalf("per-user catalog server: PUT = %d %s", w.Code, w.Body.String())
	}
}

// connectorTestCatalog is a credtemplate.Catalog of providers keyed
// app/provider.
type connectorTestCatalog map[string]struct {
	version string
	parts   []credtemplate.Declared
}

func (c connectorTestCatalog) CredentialParts(app, provider string) (string, []credtemplate.Declared, bool) {
	p, ok := c[app+"/"+provider]
	return p.version, p.parts, ok
}

// closeTestCatalog declares Close's API key as the catalog records it: a secret
// Close-API-Key and the constant Close-Scope, and a two-key vendor.
var closeTestCatalog = connectorTestCatalog{
	"close/api-key": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Close-API-Key", Secret: true},
		{In: credtemplate.InHeader, Name: "Close-Scope", Value: "mcp.read"},
	}},
	"datadog/vendor-mcp": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "DD-API-KEY", Secret: true},
		{In: credtemplate.InHeader, Name: "DD-APPLICATION-KEY", Secret: true},
	}},
	"close/scope-unset": {"1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Close-API-Key", Secret: true},
		{In: credtemplate.InHeader, Name: "Close-Scope"},
	}},
}

func TestAdminOrgConfigChecksCatalogRefAgainstTheCatalog(t *testing.T) {
	v := catalogPlacementValue
	refused := []struct{ name, cfg, field string }{
		{"a pushed part the provider does not declare", closeCatalogServer("close/api-key@1.0.0",
			`{"type":"api_key","in":"header","name":"Close-API-Key","value":"`+v+`","parts":[{"in":"header","name":"X-Other","value":"`+v+`"}]}`),
			"mcp.servers.close.credential.secret.parts[0].name"},
		{"the constant part pushed", closeCatalogServer("close/api-key@1.0.0",
			`{"type":"api_key","in":"header","name":"Close-API-Key","value":"`+v+`","parts":[{"in":"header","name":"Close-Scope","value":"`+v+`"}]}`),
			"mcp.servers.close.credential.secret.parts[0].name"},
		{"a declared secret part missing", closeCatalogServer("datadog/vendor-mcp@1.0.0",
			`{"type":"api_key","in":"header","name":"DD-API-KEY","value":"`+v+`"}`),
			"mcp.servers.close.credential.secret.parts"},
		{"a non-secret part with no value, which nothing supplies", closeCatalogServer("close/scope-unset@1.0.0", closeKeyOnly),
			"mcp.servers.close.catalog_ref"},
		{"a disabled server too", `{"mcp":{"enabled":false,"servers":{"close":{"url":"https://mcp.close.example.com/mcp","enabled":false,` +
			`"catalog_ref":"close/scope-unset@1.0.0","credential":{"mode":"shared","secret":` + closeKeyOnly + `}}}}}`,
			"mcp.servers.close.catalog_ref"},
	}
	for _, tc := range refused {
		t.Run("refused/"+tc.name, func(t *testing.T) {
			store := tenant.NewStore()
			h := NewOrgConfigHandlers(store, "adm", nil)
			h.SetConnectorCatalog(closeTestCatalog)
			w := orgsCall(h.SetOrgConfig, "PUT", "/-/orgs/o1/config?org_id=o1", tc.cfg)
			assertPlacementRefused(t, w.Code, w.Body.Bytes(), tc.field, v)
			if store.Get("o1") != nil {
				t.Fatal("a refused PUT was stored")
			}
		})
	}

	accepted := []struct{ name, cfg string }{
		{"the declared secret part; the constant comes from the catalog", closeCatalogServer("close/api-key@1.0.0", closeKeyOnly)},
		{"a minor version apart", closeCatalogServer("close/api-key@1.4.2", closeKeyOnly)},
		{"both declared secret parts", closeCatalogServer("datadog/vendor-mcp@1.0.0",
			`{"type":"api_key","in":"header","name":"DD-API-KEY","value":"`+v+`","parts":[{"in":"header","name":"DD-APPLICATION-KEY","value":"`+v+`"}]}`)},
		{"a server pushed as before, with no catalog_ref", serverSecretConfig(`{"type":"api_key","header":"x-api-key","value":"` + v + `"}`)},
	}
	for _, tc := range accepted {
		t.Run("accepted/"+tc.name, func(t *testing.T) {
			store := tenant.NewStore()
			h := NewOrgConfigHandlers(store, "adm", nil)
			h.SetConnectorCatalog(closeTestCatalog)
			if w := orgsCall(h.SetOrgConfig, "PUT", "/-/orgs/o1/config?org_id=o1", tc.cfg); w.Code != http.StatusOK {
				t.Fatalf("PUT = %d %s", w.Code, w.Body.String())
			}
			if store.Get("o1") == nil {
				t.Fatal("an accepted PUT was not stored")
			}
		})
	}

	t.Run("bulk", func(t *testing.T) {
		store := tenant.NewStore()
		h := NewOrgConfigHandlers(store, "adm", nil)
		h.SetConnectorCatalog(closeTestCatalog)
		good := closeCatalogServer("close/api-key@1.0.0", closeKeyOnly)
		bad := closeCatalogServer("close/scope-unset@1.0.0", closeKeyOnly)
		w := orgsCall(h.BulkLoadOrgConfigs, "POST", "/-/orgs/configs/bulk", `{"o2":`+good+`,"o3":`+bad+`}`)
		assertPlacementRefused(t, w.Code, w.Body.Bytes(), "mcp.servers.close.catalog_ref", v)
		if !strings.Contains(w.Body.String(), "org o3") || store.Get("o2") != nil || store.Get("o3") != nil {
			t.Fatalf("a refused bulk load: %s", w.Body.String())
		}
		if w := orgsCall(h.BulkLoadOrgConfigs, "POST", "/-/orgs/configs/bulk", `{"o2":`+good+`}`); w.Code != http.StatusOK || store.Get("o2") == nil {
			t.Fatalf("bulk = %d %s", w.Code, w.Body.String())
		}
	})
}

// Four companies change a budget. One has a server whose app has left the
// connector list, and one a server whose app is in it at another major version.
// Their changes count too: only that server is left out, and the answer names
// it. Everything else a push is refused for stays refused.
func TestAPushWithAnAppThatIsGoneCounts(t *testing.T) {
	server := func(id, ref string) string {
		return `"` + id + `":{"url":"https://mcp.example.com/` + id + `","catalog_ref":"` + ref + `","credential":{"mode":"shared","credential_id":"c","state":"active","secret":` + closeKeyOnly + `}}`
	}
	company := func(limit string, servers ...string) string {
		return `{"budgets":{"enabled":true,"org_limit":` + limit + `,"hard_limit":true},"mcp":{"enabled":true,"servers":{` + strings.Join(servers, ",") + `}}}`
	}
	gone, stays := server("old", "gone-app/vendor-mcp@1.0.0"), server("close", "close/api-key@1.0.0")
	companies := map[string][]string{"plain": nil, "stays": {stays}, "gone": {gone, stays}, "changed": {server("old", "close/api-key@2.0.0"), stays}}
	newHandlers := func() (*tenant.Store, *OrgConfigHandlers) {
		store := tenant.NewStore()
		h := NewOrgConfigHandlers(store, "adm", nil)
		h.SetConnectorCatalog(closeTestCatalog)
		return store, h
	}
	limit := func(store *tenant.Store, org string) float64 {
		if cfg := store.Get(org); cfg != nil && cfg.Budgets != nil {
			return cfg.Budgets.OrgLimit
		}
		return 0
	}

	t.Run("one by one", func(t *testing.T) {
		store, h := newHandlers()
		for org, servers := range companies {
			for _, dollars := range []string{"10", "20"} {
				w := orgsCall(h.SetOrgConfig, "PUT", "/-/orgs/"+org+"/config?org_id="+org, company(dollars, servers...))
				if w.Code != http.StatusOK {
					t.Fatalf("%s: PUT = %d %s", org, w.Code, w.Body.String())
				}
				if named := strings.Contains(w.Body.String(), `"mcp_servers_not_served":["old"]`); named != (org == "gone" || org == "changed") {
					t.Errorf("%s: the answer is %s", org, w.Body.String())
				}
			}
			if got := limit(store, org); got != 20 {
				t.Errorf("%s: the budget is %v, want the changed one, 20", org, got)
			}
		}
	})
	t.Run("all at once", func(t *testing.T) {
		store, h := newHandlers()
		var all []string
		for org, servers := range companies {
			all = append(all, `"`+org+`":`+company("20", servers...))
		}
		w := orgsCall(h.BulkLoadOrgConfigs, "POST", "/-/orgs/configs/bulk", "{"+strings.Join(all, ",")+"}")
		if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"mcp_servers_not_served":{"changed":["old"],"gone":["old"]}`) {
			t.Fatalf("bulk = %d %s", w.Code, w.Body.String())
		}
		for org := range companies {
			if got := limit(store, org); got != 20 {
				t.Errorf("%s: the budget is %v, want 20", org, got)
			}
		}
	})
	t.Run("another server's fault is still refused", func(t *testing.T) {
		store, h := newHandlers()
		w := orgsCall(h.SetOrgConfig, "PUT", "/-/orgs/gone/config?org_id=gone", company("20", gone, server("zoom", "close/scope-unset@1.0.0")))
		assertPlacementRefused(t, w.Code, w.Body.Bytes(), "mcp.servers.zoom.catalog_ref", catalogPlacementValue)
		if store.Get("gone") != nil {
			t.Error("a refused PUT was stored")
		}
	})
	t.Run("a server that is off is not named", func(t *testing.T) {
		_, h := newHandlers()
		off := strings.Replace(gone, `"url"`, `"enabled":false,"url"`, 1)
		if w := orgsCall(h.SetOrgConfig, "PUT", "/-/orgs/gone/config?org_id=gone", company("20", off)); w.Code != http.StatusOK || strings.Contains(w.Body.String(), "not_served") {
			t.Errorf("PUT = %d %s", w.Code, w.Body.String())
		}
	})
}
