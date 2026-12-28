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

// A server's entry can name tools of the server, and so can a choice and the answer to a
// question. The provider calls such a tool on its own, so a list that denies the name
// holds there as for a function: reject refuses the request, and strip takes the name
// out of the entry, or the entry with its last name. What cannot be taken out is refused.
func TestPolicyDeniesAToolThatTheRequestNamesOnAServer(t *testing.T) {
	const (
		read     = `{"type":"function","name":"read"}`
		question = `{"type":"mcp_approval_request","id":"a1","server_label":"files","name":"drop","arguments":"{}"}`
		yes      = `{"type":"mcp_approval_response","approval_request_id":"a1","approve":true}`
		no       = `{"type":"mcp_approval_response","approval_request_id":"a1","approve":false}`
		refused  = "refused"
	)
	entry := func(fields string) string {
		return `{"type":"mcp","server_label":"files","server_url":"https://example.invalid"` + fields + `}`
	}
	body := func(tools, more, input string) string {
		return `{"model":"m",` + more + `"input":[{"role":"user","content":"hi"}` + input + `],"tools":[` + tools + `]}`
	}
	stored := func(id string) []byte {
		if id != "resp_1" {
			return nil
		}
		return []byte(`{"id":"resp_1","output":[` + question + `]}`)
	}
	whole := func(tools string) string { return body(tools, "", "") }
	for _, tc := range []struct {
		name, body string
		want       string // of strip: the body, or refused
	}{
		{"among others", whole(read + `,` + entry(`,"allowed_tools":["list","drop"]`)), whole(read + `,` + entry(`,"allowed_tools":["list"]`))},
		{"alone", whole(read + `,` + entry(`,"allowed_tools":["drop"]`)), whole(read)},
		{"beside a history that nobody can read", body(entry(`,"allowed_tools":["list","drop"]`), "", `,{"type":"item_reference","id":"r1"}`), body(entry(`,"allowed_tools":["list"]`), "", `,{"type":"item_reference","id":"r1"}`)},
		{"twice", whole(read + `,` + entry(`,"allowed_tools":["drop","drop"]`)), whole(read)},
		{"with escapes", whole(read + `,` + entry(`,"allowed_tools":["dr\u006fp"]`)), whole(read)},
		{"in an object", whole(read + `,` + entry(`,"allowed_tools":{"read_only":true,"tool_names":["drop","list"]}`)), whole(read + `,` + entry(`,"allowed_tools":{"read_only":true,"tool_names":["list"]}`))},
		{"alone in an object", whole(read + `,` + entry(`,"allowed_tools":{"tool_names":["drop"],"read_only":true}`)), whole(read)},
		{"on two servers", whole(entry(`,"allowed_tools":["drop"]`) + `,{"type":"mcp","server_label":"mail","allowed_tools":["drop","send"]}`), whole(`{"type":"mcp","server_label":"mail","allowed_tools":["send"]}`)},
		{"called without a question, of all tools", whole(read + `,` + entry(`,"require_approval":{"never":{"tool_names":["drop"]}}`)), whole(read)},
		{"called with a question, of all tools", whole(read + `,` + entry(`,"require_approval":{"always":{"tool_names":["drop"]}}`)), whole(read)},
		{"called without a question, of some", whole(entry(`,"allowed_tools":["list","drop"],"require_approval":{"never":{"tool_names":["list","drop"]}}`)), whole(entry(`,"allowed_tools":["list"],"require_approval":{"never":{"tool_names":["list"]}}`))},
		{"called without a question, the only one", whole(entry(`,"allowed_tools":["list","drop"],"require_approval":{"never":{"tool_names":["drop"]}}`)), whole(entry(`,"allowed_tools":["list"],"require_approval":"always"`))},
		{"called without a question, the only one, and read_only true", whole(entry(`,"allowed_tools":["list","drop"],"require_approval":{"never":{"tool_names":["drop"],"read_only":true}}`)), whole(entry(`,"allowed_tools":["list"],"require_approval":"always"`))},
		{"called without a question, the only one, and read_only null", whole(entry(`,"allowed_tools":["list","drop"],"require_approval":{"never":{"read_only":null,"tool_names":["drop"]}}`)), whole(entry(`,"allowed_tools":["list"],"require_approval":"always"`))},
		{"called with a question, the only one", whole(entry(`,"allowed_tools":["list","drop"],"require_approval":{"always":{"tool_names":["drop"]}}`)), whole(entry(`,"allowed_tools":["list"],"require_approval":"always"`))},
		{"called with a question, the only one, and read_only true", whole(entry(`,"allowed_tools":["list","drop"],"require_approval":{"always":{"tool_names":["drop"],"read_only":true}}`)), whole(entry(`,"allowed_tools":["list"],"require_approval":{"always":{"read_only":true}}`))},
		{"both filters lose their names", whole(entry(`,"allowed_tools":["list","drop"],"require_approval":{"always":{"tool_names":["drop"]},"never":{"tool_names":["drop"]}}`)), whole(entry(`,"allowed_tools":["list"],"require_approval":"always"`))},
		{"one of two filters is left", whole(entry(`,"allowed_tools":["list","drop"],"require_approval":{"always":{"tool_names":["list"]},"never":{"tool_names":["drop"],"read_only":true}}`)), whole(entry(`,"allowed_tools":["list"],"require_approval":{"always":{"tool_names":["list"]}}`))},
		{"the other of two filters is left", whole(entry(`,"allowed_tools":["list","drop"],"require_approval":{"always":{"tool_names":["drop"]},"never":{"tool_names":["list"]}}`)), whole(entry(`,"allowed_tools":["list"],"require_approval":{"never":{"tool_names":["list"]}}`))},
		{"chosen", body(read+`,`+entry(""), `"tool_choice":{"type":"mcp","server_label":"files","name":"drop"},`, ""), refused},
		{"one of the chosen", body(read+`,`+entry(""), `"tool_choice":{"type":"allowed_tools","mode":"auto","tools":[{"type":"mcp","server_label":"files","name":"drop"}]},`, ""), refused},
		{"chosen, with a list of tools", body(read+`,`+entry(""), `"tool_choice":{"type":"mcp","server_label":"files","name":"drop","tools":[]},`, ""), refused},
		{"chosen, with a function in the list", body(read+`,`+entry(""), `"tool_choice":{"type":"mcp","server_label":"files","name":"drop","tools":[{"type":"function","name":"read"}]},`, ""), refused},
		{"a call with a yes", body(entry(""), "", `,`+question+`,`+yes), refused},
		{"a call with a yes, asked in the stored response", body(entry(""), `"previous_response_id":"resp_1",`, `,`+yes), refused},
		{"a call with a yes, asked in the stored response and repeated under another name", body(entry(""), `"previous_response_id":"resp_1",`, `,{"type":"mcp_approval_request","id":"a1","server_label":"files","name":"list","arguments":"{}"},`+yes), refused},
		{"a yes to a call that the gateway cannot see", body(entry(""), `"previous_response_id":"resp_2",`, `,`+yes), "unknown"},
	} {
		for _, list := range []string{"deny", "deny of the key"} {
			for _, action := range []string{"strip", "reject"} {
				t.Run(tc.name+"/"+list+"/"+action, func(t *testing.T) {
					cfg := config.ToolPolicyConfig{Enabled: true, Deny: []string{"drop"}, DefaultAction: action}
					rc := models.AcquireRequestContext()
					defer rc.Release()
					if list != "deny" {
						cfg.Deny = nil
						rc.Metadata["auth_denied_tools"] = "drop"
					}
					view := toolview.Responses([]byte(tc.body))
					view.ContinuesStored(stored)
					rc.PassThrough = view
					p := New(cfg, nil)
					res := p.ProcessRequest(context.Background(), rc)
					if res.Error == nil { // the policy looks once more, after the price is known
						res = p.ProcessRequest(context.Background(), rc)
					}
					want, status := tc.want, 0
					switch {
					case want == "unknown" || action == "strip" && want == refused:
						want, status = tc.body, 400
					case action == "reject":
						want, status = tc.body, 403
					}
					if got := string(view.Body()); got != want {
						t.Errorf("the provider gets\n%s\nwant\n%s", got, want)
					}
					if (res.Error == nil) != (status == 0) || res.Error != nil && res.Error.Status != status {
						t.Errorf("error %v, want the status %d", res.Error, status)
					}
				})
			}
		}
	}
	// None of these names a tool that is denied.
	for name, tc := range map[string]struct {
		body        string
		allow, deny []string
	}{
		"other names":                         {whole(entry(`,"allowed_tools":["list"]`)), nil, []string{"drop"}},
		"no names":                            {whole(entry(`,"allowed_tools":null,"require_approval":"never"`)), nil, []string{"drop"}},
		"a list that allows the server":       {whole(entry(`,"allowed_tools":["drop"]`)), []string{"mcp:files"}, nil},
		"a call with a no":                    {body(entry(""), "", `,`+question+`,`+no), nil, []string{"drop"}},
		"a yes and a choice without a server": {body(read, `"tool_choice":{"type":"mcp","server_label":"files","name":"drop"},`, `,`+question+`,`+yes), nil, []string{"drop"}},
		"a call that was made before":         {body(entry(""), "", `,{"type":"mcp_call","id":"m1","server_label":"files","name":"drop","arguments":"{}","output":"x"}`), nil, []string{"drop"}},
		"a yes that no list has a say in":     {body(entry(""), `"previous_response_id":"resp_2",`, `,`+yes), []string{"mcp"}, nil},
		"another tool chosen":                 {body(entry(""), `"tool_choice":{"type":"mcp","server_label":"files","name":"list"},`, ""), nil, []string{"drop"}},
		"a question that is not answered":     {body(entry(""), `"previous_response_id":"resp_1",`, ""), nil, []string{"drop"}},
		"a yes to a call of another tool":     {body(entry(""), "", `,{"type":"mcp_approval_request","id":"a1","server_label":"files","name":"list"},`+yes), nil, []string{"drop"}},
		"the maximum counts entries alone":    {whole(entry(`,"allowed_tools":["a","b","c"]`)), nil, []string{"drop"}},
	} {
		for _, action := range []string{"strip", "reject"} {
			t.Run(name+"/"+action, func(t *testing.T) {
				p := New(config.ToolPolicyConfig{Enabled: true, Allow: tc.allow, Deny: tc.deny, DefaultAction: action, MaxToolsPerRequest: 1}, nil)
				view := toolview.Responses([]byte(tc.body))
				view.ContinuesStored(stored)
				rc := models.AcquireRequestContext()
				defer rc.Release()
				rc.PassThrough = view
				if res := p.ProcessRequest(context.Background(), rc); res.Error != nil || string(view.Body()) != tc.body {
					t.Errorf("error %v, the provider gets\n%s\nwant\n%s", res.Error, view.Body(), tc.body)
				}
			})
		}
	}
	for _, unreadable := range []string{`"drop"`, `7`, `["list",7]`, `{"tool_names":"drop"}`, `[""]`} {
		view := toolview.Responses([]byte(whole(entry(`,"allowed_tools":` + unreadable))))
		rc := models.AcquireRequestContext()
		rc.PassThrough = view
		if res := New(config.ToolPolicyConfig{Enabled: true, Deny: []string{"other"}}, nil).ProcessRequest(context.Background(), rc); res.Error == nil || res.Error.Status != 400 {
			t.Errorf("allowed_tools %s: error %v, want 400", unreadable, res.Error)
		}
		rc.Release()
	}
}
