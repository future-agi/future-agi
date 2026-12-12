package tenant

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

var hostSelectorCatalog = placementCatalog{"weav/api-key": {"1.0.0", []credtemplate.Declared{
	{In: credtemplate.InHeader, Name: "Authorization", Prefix: "Bearer ", Secret: true},
	{In: credtemplate.InHeader, Name: "X-Weav-Cluster-Url", Customer: true, Host: &credtemplate.HostRule{Hosts: []string{"weav.cloud"}}},
}}}

func hostSelectorConfig(t *testing.T, value string) *OrgConfig {
	t.Helper()
	return mustParse(t, `{"mcp": {"servers": {"weav": {
		"url": "https://agents.weav.example.com/mcp",
		"catalog_ref": "weav/api-key@1.0.0",
		"part_values": {"X-Weav-Cluster-Url": "`+value+`"},
		"credential": {"mode": "shared", "secret": {"type": "bearer", "header": "Authorization", "value": "test-token-not-a-real-token"}}
	}}}}`)
}

// A host selector's value is held to the vendor's domains where the admin PUT
// places the credential, so a config the gateway would refuse at send time
// is refused when it is saved.
func TestMCPServerHostSelectorValue(t *testing.T) {
	if perr := hostSelectorConfig(t, "https://abc123.c0.weav.cloud").UnappliedMCPCredentialPlacement(hostSelectorCatalog); perr != nil {
		t.Fatalf("a vendor host: %v, want nil", perr)
	}
	for name, value := range map[string]string{
		"another domain": "https://abc123.evil.example.net",
		"http":           "http://abc123.weav.cloud",
		"an IP literal":  "https://10.9.8.7",
		"user info":      "https://weav.cloud@evil.example.net",
	} {
		perr := hostSelectorConfig(t, value).UnappliedMCPCredentialPlacement(hostSelectorCatalog)
		if perr == nil || perr.Field != "mcp.servers.weav.part_values" {
			t.Fatalf("%s: refusal = %v, want mcp.servers.weav.part_values", name, perr)
		}
		for _, leak := range []string{"evil", "10.9.8.7", "abc123"} {
			if strings.Contains(perr.Error(), leak) {
				t.Fatalf("%s: the refusal carries part of the value: %v", name, perr)
			}
		}
	}
}
