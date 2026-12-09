package tenancy

import (
	"encoding/json"
	"testing"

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
