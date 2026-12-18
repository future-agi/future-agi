package tenancy

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/mcp/vendors"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const apiKeyRuntimeURL = "https://runtime.example.test"

// A shared API-key app's own key reaches the gateway as the pushed secret of
// its server. That is its shared credential, not an inline one, so the
// admission policy admits the request tenancy builds from the server; a
// legacy inline credential on the same server is still refused.
func TestAPIKeyAppWithItsPushedKeyIsAdmitted(t *testing.T) {
	cat, err := connectors.Embedded()
	if err != nil {
		t.Fatal(err)
	}
	p := cat.Records.App("mailgun").Provider("futureagi-rest")
	gate, err := vendors.NewClientAdmission(cat.Records, apiKeyRuntimeURL)
	if err != nil {
		t.Fatal(err)
	}
	server := func(extra string) tenant.MCPServerSettings {
		raw := `{"mcp":{"enabled":true,"servers":{"mailgun":{"url":"` + apiKeyRuntimeURL + `/mailgun/mcp","catalog_ref":"` + p.App + "/" + p.ID + "@" + p.Version +
			`","credential":{"mode":"shared","credential_id":"credential-one","secret":{"type":"api_key","in":"header","name":"X-Mailgun-API-Key","value":"synthetic-key"}}` + extra + `}}}}`
		var cfg tenant.OrgConfig
		if err := json.Unmarshal([]byte(raw), &cfg); err != nil {
			t.Fatal(err)
		}
		s, _ := cfg.MCPServer("mailgun")
		return s
	}
	reason := func(s tenant.MCPServerSettings) string {
		req := settingsRequest(s)
		req.OrgID = "org-a"
		out := gate.AdmitClient(req)
		if out.Denial == nil {
			return ""
		}
		m, _ := out.Denial.Metadata.(map[string]any)
		r, _ := m["reason"].(string)
		return r
	}
	if got := reason(server("")); got != "" {
		t.Errorf("a shared API-key server with its pushed key was refused: %s", got)
	}
	if got := reason(server(`,"auth":{"type":"bearer","token":"synthetic-inline"}`)); got != "posture_unavailable" {
		t.Errorf("a legacy inline credential on the server: reason %q, want posture_unavailable", got)
	}
}
