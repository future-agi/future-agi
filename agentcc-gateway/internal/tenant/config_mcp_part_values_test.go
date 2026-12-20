package tenant

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

// A server added from a provider with customer-set key parts (Axiom's
// organization ID) records their values as part_values: plain org server
// config, beside url_variables, which the gateway fills into the request at
// send time. Never a secret, so never in the vault.

func partValuesConfig(t *testing.T, partValues string) *OrgConfig {
	t.Helper()
	extra := ""
	if partValues != "" {
		extra = `, "part_values": ` + partValues
	}
	return mustParse(t, `{"mcp": {"servers": {"axiom": {
		"url": "https://mcp.axiom.example.com/mcp",
		"catalog_ref": "axiom/api-key@1.0.0"`+extra+`,
		"credential": {"mode": "shared", "secret": {"type": "bearer", "header": "Authorization", "value": "test-token-not-a-real-token"}}
	}}}}`)
}

var partValuesCatalog = placementCatalog{"axiom/api-key": {"1.0.0", []credtemplate.Declared{
	{In: credtemplate.InHeader, Name: "Authorization", Prefix: "Bearer ", Secret: true},
	{In: credtemplate.InHeader, Name: "x-axiom-org-id", Customer: true},
}}}

func TestMCPServerPartValues(t *testing.T) {
	t.Run("part_values read back and round trip", func(t *testing.T) {
		cfg := partValuesConfig(t, `{"x-axiom-org-id": "acme-org-7f3a"}`)
		s, ok := cfg.MCPServer("axiom")
		if !ok || s.PartValues["x-axiom-org-id"] != "acme-org-7f3a" || len(s.PartValues) != 1 {
			t.Fatalf("settings part_values = %v", s.PartValues)
		}
		raw, err := json.Marshal(cfg.MCP.Servers["axiom"])
		if err != nil || !strings.Contains(string(raw), `"part_values":{"x-axiom-org-id":"acme-org-7f3a"}`) {
			t.Fatalf("encoded %s, %v", raw, err)
		}
	})

	t.Run("a server without them encodes no part_values key", func(t *testing.T) {
		raw, err := json.Marshal(partValuesConfig(t, "").MCP.Servers["axiom"])
		if err != nil || strings.Contains(string(raw), "part_values") {
			t.Fatalf("encoded %s, %v", raw, err)
		}
	})

	t.Run("the placement check fills them from the config", func(t *testing.T) {
		if perr := partValuesConfig(t, `{"x-axiom-org-id": "acme-org-7f3a"}`).UnappliedMCPCredentialPlacement(partValuesCatalog); perr != nil {
			t.Fatalf("UnappliedMCPCredentialPlacement = %v, want nil", perr)
		}
	})

	for name, tc := range map[string]struct{ values, value string }{
		"no part_values":     {"", ""},
		"an empty object":    {`{}`, ""},
		"an unknown name":    {`{"x-axiom-org-id": "acme-org-7f3a", "x-extra": "extra-test-value"}`, "extra-test-value"},
		"a value with space": {`{"x-axiom-org-id": "acme org"}`, "acme org"},
		"an empty value":     {`{"x-axiom-org-id": ""}`, ""},
	} {
		t.Run("refused: "+name, func(t *testing.T) {
			perr := partValuesConfig(t, tc.values).UnappliedMCPCredentialPlacement(partValuesCatalog)
			if perr == nil || perr.Field != "mcp.servers.axiom.part_values" {
				t.Fatalf("UnappliedMCPCredentialPlacement = %v, want a refusal naming mcp.servers.axiom.part_values", perr)
			}
			if tc.value != "" && (strings.Contains(perr.Error(), tc.value) || strings.Contains(perr.Reason, "acme-org-7f3a")) {
				t.Fatalf("the refusal carries a value: %v", perr)
			}
		})
	}
}
