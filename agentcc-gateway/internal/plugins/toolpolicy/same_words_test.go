package toolpolicy

import (
	"context"
	"encoding/json"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/toolview"
)

// A list means the same on every route: a custom tool goes by its own name or by
// "custom", an MCP server by "mcp:<its name>" or by "mcp", and the name of a tool on a
// server that the request gives holds in a list of denied tools.
func TestAListMeansTheSameOnEveryRoute(t *testing.T) {
	const (
		all    = "all"
		less   = "less" // the server without the denied tool
		absent = "gone"
	)
	server := func(names ...string) string {
		quoted, _ := json.Marshal(names)
		return string(quoted)
	}
	type route struct {
		name   string
		custom bool
		body   func(names string) string
	}
	routes := []route{
		{"chat", true, func(names string) string {
			return `{"model":"m","messages":[{"role":"user","content":"hi"}],"tools":[{"type":"function","function":{"name":"read"}},{"type":"custom","custom":{"name":"shell"}},{"type":"mcp","server_label":"files","server_url":"https://example.invalid","allowed_tools":` + names + `}]}`
		}},
		{"responses", true, func(names string) string {
			return `{"model":"m","input":"hi","tools":[{"type":"function","name":"read"},{"type":"custom","name":"shell"},{"type":"mcp","server_label":"files","server_url":"https://example.invalid","allowed_tools":` + names + `}]}`
		}},
		{"messages", false, func(names string) string {
			return `{"model":"m","max_tokens":8,"messages":[{"role":"user","content":"hi"}],"tools":[{"name":"read","input_schema":{"type":"object"}}],"mcp_servers":[{"type":"url","name":"files","url":"https://example.invalid","tool_configuration":{"enabled":true,"allowed_tools":` + names + `}}]}`
		}},
	}
	for _, tc := range []struct {
		name          string
		allow, deny   []string
		names         string // of the tools on the server
		shell, server string
	}{
		{"another tool", nil, []string{"other"}, server("list", "drop"), all, all},
		{"the custom tool by its name", nil, []string{"shell"}, server("list"), absent, all},
		{"every custom tool", nil, []string{"custom"}, server("list"), absent, all},
		{"the server by its name", nil, []string{"mcp:files"}, server("list"), all, absent},
		{"every server", nil, []string{"mcp"}, server("list"), all, absent},
		{"another server", nil, []string{"mcp:mail"}, server("list"), all, all},
		{"one of two tools on the server", nil, []string{"drop"}, server("list", "drop"), all, less},
		{"the only tool on the server", nil, []string{"drop"}, server("drop"), all, absent},
		{"allowed by their names", []string{"read", "shell", "mcp:files"}, nil, server("list"), all, all},
		{"allowed by their types", []string{"read", "custom", "mcp"}, nil, server("list"), all, all},
		{"allowed, and one tool denied", []string{"read", "custom", "mcp"}, []string{"drop"}, server("list", "drop"), all, less},
		{"not allowed", []string{"read"}, nil, server("list"), absent, absent},
	} {
		for _, r := range routes {
			for _, action := range []string{"strip", "reject"} {
				t.Run(tc.name+"/"+r.name+"/"+action, func(t *testing.T) {
					p := New(config.ToolPolicyConfig{Enabled: true, Allow: tc.allow, Deny: tc.deny, DefaultAction: action}, nil)
					rc := models.AcquireRequestContext()
					defer rc.Release()
					body := r.body(tc.names)
					var sent func() string
					switch r.name {
					case "chat":
						var req models.ChatCompletionRequest
						if err := json.Unmarshal([]byte(body), &req); err != nil {
							t.Fatal(err)
						}
						rc.Request = &req
						sent = func() string { raw, _ := json.Marshal(req.Tools); return string(raw) }
					case "responses":
						view := toolview.Responses([]byte(body))
						rc.PassThrough, sent = view, func() string { return string(view.Body()) }
					default:
						view := toolview.Anthropic([]byte(body))
						rc.PassThrough, sent = view, func() string { return string(view.Body()) }
					}
					res := p.ProcessRequest(context.Background(), rc)
					touched := tc.server != all || r.custom && tc.shell != all
					if action == "reject" && touched {
						if res.Error == nil || res.Error.Status != 403 {
							t.Fatalf("error %v, want 403", res.Error)
						}
						return
					}
					if res.Error != nil {
						t.Fatal(res.Error)
					}
					got := sent()
					for name, want := range map[string]bool{
						`"read"`:  true,
						`"shell"`: r.custom && tc.shell == all,
						`"files"`: tc.server != absent,
						`"list"`:  tc.server != absent && strings.Contains(tc.names, "list"),
						`"drop"`:  tc.server == all && strings.Contains(tc.names, "drop"),
					} {
						if strings.Contains(got, name) != want {
							t.Errorf("%s is sent: %v, want %v: %s", name, !want, want, got)
						}
					}
					names := "" // that were taken out, those of a whole entry too
					switch tc.server {
					case less:
						names = "1"
					case absent:
						names = strconv.Itoa(strings.Count(tc.names, ",") + 1)
					}
					if counted := rc.Metadata["tool_names_filtered"]; counted != names {
						t.Errorf("%q names are counted as taken out, want %q", counted, names)
					}
				})
			}
		}
	}
}

// An entry of chat whose name cannot be read is refused where a list denies tools. One
// that gives no name goes by its type, as before.
func TestChatToolsWithoutAReadableName(t *testing.T) {
	for _, tc := range []struct {
		tool   string
		deny   []string
		status int
		stays  bool
	}{
		{`{"type":"custom","custom":{"name":"shell","name":"other"}}`, []string{"shell"}, 400, false},
		{`{"type":"custom","custom":{"name":"other"},"name":"shell"}`, []string{"shell"}, 400, false},
		{`{"type":"custom","custom":{"name":7}}`, []string{"shell"}, 400, false},
		{`{"type":"mcp","server_label":"files","allowed_tools":["list"],"allowed_tools":["drop"]}`, []string{"drop"}, 400, false},
		{`{"type":"mcp","server_label":"files","allowed_tools":"drop"}`, []string{"drop"}, 400, false},
		{`{"type":"mcp","allowed_tools":["drop"]}`, []string{"drop"}, 400, false},
		{`{"type":"mcp","server_label":"files","allowed_tools":"drop"}`, nil, 0, true},
		{`{"type":"mcp","url":"https://example.invalid"}`, []string{"drop"}, 0, true},
		{`{"type":"mcp","url":"https://example.invalid"}`, []string{"mcp"}, 0, false},
		{`{"type":"custom"}`, []string{"shell"}, 0, true},
		{`{"type":"custom"}`, []string{"custom"}, 0, false},
		{`{"type":"custom","name":"shell"}`, []string{"shell"}, 0, false},
		// The same name in both places is one name.
		{`{"type":"custom","custom":{"name":"shell"},"name":"shell"}`, []string{"shell"}, 0, false},
		{`{"type":"custom","custom":{"name":"shell"},"name":"shell"}`, []string{"drop"}, 0, true},
		// A server without a label that names no tools goes by its type.
		{`{"type":"mcp","url":"https://example.invalid","require_approval":"never","allowed_tools":[]}`, []string{"drop"}, 0, true},
		{`{"type":"mcp","url":"https://example.invalid","require_approval":"never"}`, []string{"mcp"}, 0, false},
		{`{"type":"mcp","require_approval":{"never":{"tool_names":["drop"]}}}`, []string{"drop"}, 400, false},
	} {
		t.Run(tc.tool+strings.Join(tc.deny, ","), func(t *testing.T) {
			allow := []string(nil)
			if tc.deny == nil {
				allow = []string{"mcp"}
			}
			var req models.ChatCompletionRequest
			if err := json.Unmarshal([]byte(`{"model":"m","messages":[],"tools":[`+tc.tool+`]}`), &req); err != nil {
				t.Fatal(err)
			}
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Request = &req
			res := New(config.ToolPolicyConfig{Enabled: true, Allow: allow, Deny: tc.deny}, nil).ProcessRequest(context.Background(), rc)
			if tc.status != 0 {
				if res.Error == nil || res.Error.Status != tc.status {
					t.Fatalf("error %v, want %d", res.Error, tc.status)
				}
				return
			}
			if res.Error != nil || (len(req.Tools) == 1) != tc.stays {
				t.Errorf("error %v, %d tools left, want the tool there: %v", res.Error, len(req.Tools), tc.stays)
			}
		})
	}
}

// serverRequest is a request on a route with one server that has the fields given.
func serverRequest(t *testing.T, route, fields string) (*models.RequestContext, func() string) {
	t.Helper()
	rc := models.AcquireRequestContext()
	t.Cleanup(rc.Release)
	switch route {
	case "chat":
		var req models.ChatCompletionRequest
		if err := json.Unmarshal([]byte(`{"model":"m","messages":[],"tools":[{"type":"mcp","server_label":"files","server_url":"https://example.invalid",`+fields+`}]}`), &req); err != nil {
			t.Fatal(err)
		}
		rc.Request = &req
		return rc, func() string { raw, _ := json.Marshal(req.Tools); return string(raw) }
	case "responses":
		view := toolview.Responses([]byte(`{"model":"m","input":"hi","tools":[{"type":"mcp","server_label":"files","server_url":"https://example.invalid",` + fields + `}]}`))
		rc.PassThrough = view
		return rc, func() string { return string(view.Body()) }
	}
	view := toolview.Anthropic([]byte(`{"model":"m","max_tokens":8,"messages":[{"role":"user","content":"hi"}],"mcp_servers":[{"type":"url","name":"files","url":"https://example.invalid",` + fields + `}]}`))
	rc.PassThrough = view
	return rc, func() string { return string(view.Body()) }
}

// offers is the field in which a server's entry on a route lists the tools it offers.
func offers(route, names string) string {
	if route == "messages" {
		return `"tool_configuration":{"allowed_tools":` + names + `}`
	}
	return `"allowed_tools":` + names
}

var serverRoutes = []string{"chat", "responses", "messages"}

// A list of tools on a server that cannot be read may hold a denied one. It is refused
// where a list denies tools, and goes on where none does.
func TestAServerListThatCannotBeReadIsRefusedOnlyWhereAListDenies(t *testing.T) {
	for _, route := range serverRoutes {
		for _, names := range []string{`"drop"`, `["list",""]`, `[{"name":"drop"}]`} {
			rc, sent := serverRequest(t, route, offers(route, names))
			before := sent()
			allows := New(config.ToolPolicyConfig{Enabled: true, Allow: []string{"mcp"}}, nil)
			if res := allows.ProcessRequest(context.Background(), rc); res.Error != nil || sent() != before {
				t.Errorf("%s, %s, a list of allowed tools: %v, sent %s", route, names, res.Error, sent())
			}
			rc, _ = serverRequest(t, route, offers(route, names))
			denies := New(config.ToolPolicyConfig{Enabled: true, Deny: []string{"other"}}, nil)
			if res := denies.ProcessRequest(context.Background(), rc); res.Error == nil || res.Error.Status != 400 {
				t.Errorf("%s, %s, a list of denied tools: %v, want 400", route, names, res.Error)
			}
		}
	}
}

// A name that stands in several lists of one server, or many times in one, is one tool.
// The time grows with the length of the list, not with its square: 40,000 names took
// 19 seconds.
func TestADeniedNameThatStandsOftenIsOneToolAndTakesNoTime(t *testing.T) {
	names := `["drop"` + strings.Repeat(`,"drop"`, 39_999) + `]`
	for _, route := range serverRoutes {
		t.Run(route, func(t *testing.T) {
			rc, sent := serverRequest(t, route, offers(route, `["list","drop"]`)+`,"require_approval":{"never":{"tool_names":`+names+`}}`)
			started := time.Now()
			res := New(config.ToolPolicyConfig{Enabled: true, Deny: []string{"drop"}}, nil).ProcessRequest(context.Background(), rc)
			took := time.Since(started)
			if res.Error != nil || strings.Contains(sent(), "drop") || !strings.Contains(sent(), `"list"`) {
				t.Fatalf("error %v, sent %.300s", res.Error, sent())
			}
			if counted := rc.Metadata["tool_names_filtered"]; counted != "1" {
				t.Errorf("%q tools are counted, want 1", counted)
			}
			t.Logf("%s: %s", route, took)
			if took > 4*time.Second { // room for a loaded machine
				t.Errorf("a list of 40,000 names took %s", took)
			}
		})
	}
}

// A request whose time is over is not read to its end, and says so.
func TestAToolPolicyEndsWithTheTimeOfTheRequest(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	for _, route := range serverRoutes {
		rc, _ := serverRequest(t, route, offers(route, `["list","drop"]`))
		res := New(config.ToolPolicyConfig{Enabled: true, Deny: []string{"drop"}}, nil).ProcessRequest(ctx, rc)
		if want := models.ErrEndedBeforeCall(ctx); res.Error == nil || res.Error.Code != want.Code || res.Error.Status != want.Status {
			t.Errorf("%s: %v, want %v", route, res.Error, want)
		}
	}
}
