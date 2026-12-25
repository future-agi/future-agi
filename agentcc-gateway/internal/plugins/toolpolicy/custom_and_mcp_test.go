package toolpolicy

import (
	"context"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/toolview"
)

// A custom tool of the Responses API goes by its own name, an MCP server by
// "mcp:<label>", and both also by their type, as a list for chat names them.
func TestPolicyNamesCustomToolsAndMCPServersOfResponses(t *testing.T) {
	const body = `{"model":"m","input":"hi","tools":[{"type":"function","name":"read"},{"type":"custom","name":"shell"},{"type":"mcp","server_label":"files","server_url":"https://example.invalid"}]}`
	all := []string{"read", "shell", "files"}
	for _, tc := range []struct {
		name        string
		allow, deny []string
		stay        []string
	}{
		{"none denied", nil, []string{"other"}, all},
		{"the name of a custom tool", nil, []string{"shell"}, []string{"read", "files"}},
		{"all custom tools", nil, []string{"custom"}, []string{"read", "files"}},
		{"the name of a server", nil, []string{"mcp:files"}, []string{"read", "shell"}},
		{"all servers", nil, []string{"mcp"}, []string{"read", "shell"}},
		{"another server", nil, []string{"mcp:mail"}, all},
		{"a label alone is no server", nil, []string{"files"}, all},
		{"only a name allowed", []string{"read"}, nil, []string{"read"}},
		{"a custom tool and a server allowed by name", []string{"shell", "mcp:files"}, nil, []string{"shell", "files"}},
		{"both allowed by type", []string{"custom", "mcp"}, nil, []string{"shell", "files"}},
		{"allowed by type, denied by name", []string{"read", "custom"}, []string{"shell"}, []string{"read"}},
	} {
		for _, action := range []string{"strip", "reject"} {
			t.Run(tc.name+"/"+action, func(t *testing.T) {
				p := New(config.ToolPolicyConfig{Enabled: true, Allow: tc.allow, Deny: tc.deny, DefaultAction: action}, nil)
				view := toolview.Responses([]byte(body))
				rc := models.AcquireRequestContext()
				defer rc.Release()
				rc.PassThrough = view
				res := p.ProcessRequest(context.Background(), rc)
				if action == "reject" {
					if refused := res.Error != nil; refused != (len(tc.stay) < len(all)) {
						t.Errorf("error %v, want one only when a tool is denied", res.Error)
					}
					return
				}
				if res.Error != nil {
					t.Fatal(res.Error)
				}
				for _, tool := range all {
					want := false
					for _, stays := range tc.stay {
						want = want || stays == tool
					}
					if got := strings.Contains(string(view.Body()), `"`+tool+`"`); got != want {
						t.Errorf("%s is there: %v, want %v: %s", tool, got, want, view.Body())
					}
				}
			})
		}
	}
}
