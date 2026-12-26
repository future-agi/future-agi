package mcp

import (
	"encoding/json"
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
	for name, tc := range map[string]struct{ cfg, rule string }{
		"its server is no member":              {desk(`"members":["docs"]`), ruleMembers},
		"flat names":                           {desk(`"members":["github"],"naming":"flat"`), ruleRenamed},
		"its server is a member by an account": {desk(`"members":["github@work"]`), ruleRenamed},
		"a name of its own":                    {desk(`"members":["github"],"overrides":{"github/echo":{"name":"say"}}`), ruleRenamed},
		"excluded":                             {desk(`"members":["github"],"tools":{"exclude":["github/echo"]}`), ruleTools},
		"not included":                         {desk(`"members":["github"],"tools":{"include":["github/other"]}`), ruleTools},
		"hidden":                               {desk(`"members":["github"],"overrides":{"github/echo":{"hidden":true}}`), ruleTools},
		"a name that the gateway has itself":   {desk(`"members":["github"],"overrides":{"github/echo":{"name":"search_tools"}}`), ruleSameName},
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
