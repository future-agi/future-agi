package mcp

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
)

// A listed tool that the org's default virtual server does not serve by the
// name of the list does not run. The admin's answer names the setting, and a
// key's answer to the same name does not.
func TestAdminTryToolNamesTheSettingThatKeepsAToolOut(t *testing.T) {
	desk := func(rest string) string {
		return `{"mcp":{"enabled":true,"access":{"default":"allow"},"servers":{"github":{"url":"https://org.example/mcp"},"docs":{"url":"https://docs.example/mcp"}},` +
			`"virtual_servers":{"desk":{"id":"` + vsEng + `","access":{"default_for_org":true},` + rest + `}}}}`
	}
	const flat = `,"naming":"flat"`
	const accountToo = `"members":["github","github@work"]`
	for name, tc := range map[string]struct{ cfg, rule string }{
		"its server is no member":              {desk(`"members":["docs"]`), ruleMembers},
		"flat names":                           {desk(`"members":["github"],"naming":"flat"`), ruleFlat},
		"its server is a member by an account": {desk(`"members":["github@work"]`), ruleAccount},
		"flat names and an account":            {desk(`"members":["github@work"]` + flat), ruleAccount},
		"left out, and its account is served":  {desk(accountToo + `,"tools":{"include":["github@work/*"]}`), ruleTools},
		"hidden, and its account is served":    {desk(accountToo + `,"overrides":{"github/echo":{"hidden":true},"github@work/echo":{"title":"Echo"}}`), ruleHidden},
		"a name of its own":                    {desk(`"members":["github"],"overrides":{"github/echo":{"name":"say"}}`), ruleRenamed},
		"flat names and a name of its own":     {desk(`"members":["github"],"naming":"flat","overrides":{"github/echo":{"name":"say"}}`), ruleRenamed},
		"excluded":                             {desk(`"members":["github"],"tools":{"exclude":["github/echo"]}`), ruleTools},
		"not included":                         {desk(`"members":["github"],"tools":{"include":["github/other"]}`), ruleTools},
		"hidden":                               {desk(`"members":["github"],"overrides":{"github/echo":{"hidden":true}}`), ruleHidden},
		"hidden and excluded":                  {desk(`"members":["github"],"tools":{"exclude":["github/echo"]},"overrides":{"github/echo":{"hidden":true}}`), ruleTools},
		"a name that the gateway has itself":   {desk(`"members":["github"],"overrides":{"github/echo":{"name":"search_tools"}}`), ruleTaken},
		"an account label that cannot be used": {desk(`"members":["github@a__b"]`), ruleLabel},
		"served":                               {desk(`"members":["github"]`), ""},
	} {
		t.Run(name, func(t *testing.T) {
			f := newTryToolFixture(t, tc.cfg)
			res := f.adminRun(t, nil)
			if tc.rule == "" {
				if res.Error != "" || res.Code != "" || res.Rule != "" || f.upstreamCalls() != 1 {
					t.Fatalf("a served tool answered %+v with %d upstream calls, want one call and no rule", res, f.upstreamCalls())
				}
				return
			}
			if res.Code != "tool_not_found" || res.Rule != tc.rule || f.upstreamCalls() != 0 {
				t.Fatalf("Try a tool answered %+v with %d upstream calls, want tool_not_found by %s and no call", res, f.upstreamCalls(), tc.rule)
			}
			call := &Message{JSONRPC: "2.0", ID: json.RawMessage(`3`), Method: MethodToolsCall, Params: json.RawMessage(`{"name":"github__echo","arguments":{}}`)}
			answer := postMCP(t, f.Server, call, f.key).Body.String()
			if !strings.Contains(answer, "Unknown tool: github__echo") || strings.Contains(answer, "virtual_server") {
				t.Fatalf("a key's call answered %s, want an unknown tool and no setting", answer)
			}
		})
	}
}

// Flat names, and the chosen tool's server only by an account: the account stays
// when the names are prefixed, also where another server's tool has the flat name.
func TestAdminTryToolNamesTheAccountBeforeTheName(t *testing.T) {
	const cfg = `{"mcp":{"enabled":true,"access":{"default":"allow"},"servers":{"github":{"url":"https://org.example/mcp"},"docs":{"url":"https://docs.example/mcp"}},` +
		`"virtual_servers":{"desk":{"id":"` + vsEng + `","members":["docs","github@work"],"naming":"flat","access":{"default_for_org":true}%s}}}}`
	for name, rest := range map[string]string{
		"another server's tool has the flat name": "",
		"it was given that name":                  `,"overrides":{"docs/other":{"name":"echo"},"docs/echo":{"hidden":true}}`,
	} {
		t.Run(name, func(t *testing.T) {
			f := newTryToolFixture(t, fmt.Sprintf(cfg, rest))
			pool := f.ten.pools["org-a"].(*w3bPool)
			docs := pool.servers["github"]
			docs.ID = "docs"
			docs.Tools = append([]Tool{pinTool(t, string(fakeTool("other")))}, docs.Tools...)
			pool.servers["docs"] = docs
			if res := f.adminRun(t, nil); res.Code != "tool_not_found" || res.Rule != ruleAccount || f.upstreamCalls() != 0 {
				t.Fatalf("Try a tool answered %+v with %d upstream calls, want tool_not_found by %s and no call", res, f.upstreamCalls(), ruleAccount)
			}
		})
	}
}

// The admin chooses a tool of the list. When the virtual server gives its name to
// another tool, that one does not run in its place.
func TestAdminTryToolRunsNoOtherTool(t *testing.T) {
	const cfg = `{"mcp":{"enabled":true,"access":{"default":"allow"},"servers":{"github":{"url":"https://org.example/mcp"}},` +
		`"virtual_servers":{"desk":{"id":"` + vsEng + `","members":["github"],"access":{"default_for_org":true}%s}}%s}}`
	// The first of two tools that want a name has it.
	const lent = `,"overrides":{"github/another":{"name":"github__echo"}}`
	for name, tc := range map[string]struct {
		rest, pins, second, code, rule string
		keyCalls                       int
	}{
		"its name is another tool's":               {`,"overrides":{"github/echo":{"name":"old_echo"},"github/other":{"name":"github__echo"}}`, "", "other", "tool_not_found", ruleRenamed, 1},
		"another tool was given its name":          {lent, "", "another", "tool_quarantined", ruleGiven, 1},
		"another tool was given its flat name":     {`,"naming":"flat","overrides":{"github/another":{"name":"echo"}}`, "", "another", "tool_not_found", ruleGiven, 0},
		"a tool of the same name but for capitals": {"", "", "Echo", "tool_quarantined", ruleSameName, 0},
		// Without the override it has the same name.
		"another tool was given its usual name": {`,"overrides":{"github/Echo":{"name":"github__Echo"}}`, "", "Echo", "tool_quarantined", ruleSameName, 0},
		"its definition waits for a review":     {"", `,"pinning":{"pins":{"github/echo":"sha256:` + strings.Repeat("0", 64) + `"}}`, "other", "tool_quarantined", ruleReview, 0},
	} {
		t.Run(name, func(t *testing.T) {
			f := newTryToolFixture(t, fmt.Sprintf(cfg, tc.rest, tc.pins))
			f.SetDeps(Deps{Pins: OrgPins{}})
			pool := f.ten.pools["org-a"].(*w3bPool)
			ps := pool.servers["github"]
			ps.Tools = append(ps.Tools, pinTool(t, string(fakeTool(tc.second))))
			pool.servers["github"] = ps
			// The second look at the names holds the newcomer: a name keeps the tool that had it.
			f.adminRun(t, nil)
			if res := f.adminRun(t, nil); res.Code != tc.code || res.Rule != tc.rule || res.ServerID != "github" || f.upstreamCalls() != 0 {
				t.Fatalf("Try a tool answered %+v with %d upstream calls, want %s by %s and no call", res, f.upstreamCalls(), tc.code, tc.rule)
			}
			call := &Message{JSONRPC: "2.0", ID: json.RawMessage(`3`), Method: MethodToolsCall, Params: json.RawMessage(`{"name":"github__echo","arguments":{}}`)}
			answer := postMCP(t, f.Server, call, f.key).Body.String()
			if f.upstreamCalls() != tc.keyCalls || strings.Contains(answer, "virtual_server") || strings.Contains(answer, "tool_revisions") {
				t.Fatalf("a key's call answered %s with %d upstream calls, want %d and no setting", answer, f.upstreamCalls(), tc.keyCalls)
			}
		})
	}
}
