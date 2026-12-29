package tenancy

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// refCatalog holds one provider, fixture/provider, with no credential parts.
type refCatalog struct{}

func (refCatalog) CredentialParts(app, provider string) (string, []credtemplate.Declared, bool) {
	return "1.0.0", nil, app == "fixture" && provider == "provider"
}

func savedRefConfig(t *testing.T) *tenant.OrgConfig {
	t.Helper()
	var cfg tenant.OrgConfig
	if err := json.Unmarshal([]byte(`{"mcp":{"enabled":true,"servers":{
		"live":{"url":"https://fixture.invalid/live","catalog_ref":"fixture/provider@1.0.0"},
		"saved-open":{"url":"https://fixture.invalid/open","catalog_ref":"staging-mock-open/mcp@1.0.0"},
		"saved-oauth":{"url":"https://fixture.invalid/oauth","catalog_ref":"staging-mock-oauth/mcp@1.0.0","credential_mode":"shared_oauth"},
		"plain":{"url":"https://fixture.invalid/plain"}}}}`), &cfg); err != nil {
		t.Fatal(err)
	}
	return &cfg
}

// With the test-only flag unset, a saved server whose catalog_ref names an app
// or provider that is not in the gateway's loaded catalog (which never holds a
// test-only app unless the flag is 1) is not admitted, whatever its credential
// (none, or a shared sign-in): nothing is built for it, so no call reaches its
// upstream. It is not a load error, which would hold the org's whole pool at its
// last known good: the org's other servers are admitted. A server added from a
// catalog record that is there, and one added by URL, are unaffected.
func TestSavedCatalogRefNotInTheCatalogIsNotAdmittedWithTheFlagUnset(t *testing.T) {
	t.Setenv("AGENTCC_ALLOW_TEST_CONNECTORS", "")
	specs, errs := orgSpecsForRelease(savedRefConfig(t), refCatalog{}, true)
	if len(errs) != 0 {
		t.Fatalf("load errors %v: a refused saved server must not hold the pool back", errs)
	}
	for _, id := range []string{"saved-open", "saved-oauth"} {
		if _, admitted := specs[id]; admitted {
			t.Errorf("%s was admitted", id)
		}
	}
	for _, id := range []string{"live", "plain"} {
		if _, admitted := specs[id]; !admitted {
			t.Errorf("%s was not admitted", id)
		}
	}
}

// With the flag at 1 (a staging gateway), nothing changes: the saved servers are
// admitted as before.
func TestSavedCatalogRefIsAdmittedAsBeforeWithTheFlagOn(t *testing.T) {
	t.Setenv("AGENTCC_ALLOW_TEST_CONNECTORS", "1")
	specs, errs := orgSpecsForRelease(savedRefConfig(t), refCatalog{}, true)
	if len(errs) != 0 {
		t.Fatal(errs)
	}
	for _, id := range []string{"live", "saved-open", "saved-oauth", "plain"} {
		if _, admitted := specs[id]; !admitted {
			t.Errorf("%s was not admitted with the flag on", id)
		}
	}
}

// A server whose app has left the list, or is in it at another major version
// than its stored key was made for, is not built and says why in its status. The
// company's other servers are served, from the first config on.
func TestAServerWhoseAppChangedTakesNoOtherAway(t *testing.T) {
	r := newRig(t, Options{Catalog: refCatalog{}, MCP: config.MCPConfig{CatalogEnabled: true}})
	key := `"credential":{"mode":"shared","credential_id":"c","state":"active","secret":{"type":"bearer","in":"header","name":"Authorization","value":"made-up"}}`
	for id := range map[string]bool{"plain": true, "stays": true, "gone": true, "changed": true} {
		r.factory.upstream("https://"+id+".example.com/mcp", id+"_tool")
	}
	server := func(id, ref string) string {
		return `"` + id + `":{"url":"https://` + id + `.example.com/mcp","catalog_ref":"` + ref + `",` + key + `}`
	}
	r.push("org-a", 1, `{"enabled":true,"servers":{"plain":{"url":"https://plain.example.com/mcp"},`+
		server("stays", "fixture/provider@1.4.0")+`,`+server("gone", "old/app@1.0.0")+`,`+server("changed", "fixture/provider@2.0.0")+`}}`)
	_, pool := r.resolve("org-a")
	for _, id := range []string{"plain", "stays"} {
		eventually(t, id+" connected", func() bool { s, _ := pool.Server(id); return s.Healthy })
	}
	why := map[string]string{}
	for _, s := range pool.Servers() {
		why[s.ID] = s.LastError
	}
	for id, want := range map[string]string{"gone": "is not in the connector list", "changed": "has changed since it was added"} {
		if n := r.factory.buildsOf(id); n != 0 {
			t.Errorf("%s was built %d times", id, n)
		}
		if !strings.Contains(why[id], want) {
			t.Errorf("%s: status %q, want the reason", id, why[id])
		}
	}
	r.push("org-a", 2, `{"enabled":true,"servers":{"plain":{"url":"https://plain.example.com/mcp"}}}`)
	_, pool = r.resolve("org-a")
	if rows := pool.Servers(); len(rows) != 1 {
		t.Errorf("after the servers were removed the status has %d rows, want 1", len(rows))
	}
}
