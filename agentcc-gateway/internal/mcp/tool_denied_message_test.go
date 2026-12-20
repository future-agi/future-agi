package mcp

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/contracts/schematest"
)

func TestToolDeniedMessages(t *testing.T) {
	const defaultView = `{"mcp":{"servers":{"srv":{"url":"https://example.test/mcp"}}}}`
	const virtualView = `{"mcp":{"virtual_servers":{"eng":{"id":"` + vsEng + `","members":["srv"],"access":{"default_for_org":true}}}}}`
	const restrictedView = `{"mcp":{"virtual_servers":{"eng":{"id":"` + vsEng + `","members":["srv"],"access":{"default_for_org":true,"rules":[{"allow":["srv/*"]},{"deny":["srv/echo"]}]}}}}}`
	for _, tc := range []struct {
		name, config, rule, vs string
		want                   []string
	}{
		{"default", defaultView, "access.default", "", []string{
			"MCP access default (access.default) is Deny",
			"An Owner or Admin can allow this tool in Gateway > Settings > Deny rules",
			"Default access under MCP access default",
		}},
		{"virtual-access-rule", restrictedView, "access.rules[1]", vsEng, []string{
			"virtual server access rule (access.rules[1])",
			"An Owner or Admin can allow this tool in Gateway > Settings > Deny rules",
			"Edit or Remove on rule #2 of this virtual server under MCP access rules",
		}},
		{"key-allow-list", virtualView, "key.mcp_allowed_tools", vsEng, []string{
			"API key's MCP allow list (key.mcp_allowed_tools)", "not in the Console's key editor", "ask the gateway operator to add the tool to the key's allow list",
		}},
		{"key-deny-list", virtualView, "key.mcp_denied_tools", vsEng, []string{
			"API key's MCP deny list (key.mcp_denied_tools)", "not in the Console's key editor", "ask the gateway operator to remove the tool from the key's deny list",
		}},
		{"request-header", virtualView, "header", vsEng, []string{
			"request's own x-agentcc-mcp-allow-tools header narrowed access", "widen it within what the API key allows",
		}},
		{"callback-claim", virtualView, "callback", vsEng, []string{
			"callback token's allowed_tools claim", "Changing virtual servers cannot widen this token", "ask the token issuer for a new token that allows this tool",
		}},
		{"policy-rule", virtualView, "policy:no-echo", vsEng, []string{
			"MCP tool policy rule (policy:no-echo)", "Ask the gateway operator to allow this tool in that policy",
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newVSFixture(t, tc.config)
			registerTools(f.Server, "srv", "echo")
			headers := map[string]string{}
			const privateScope = "private-scope-marker"
			switch tc.name {
			case "key-allow-list", "key-deny-list":
				key := struct{ allowed, denied []string }{}
				if tc.name == "key-allow-list" {
					key.allowed = []string{privateScope}
				} else {
					key.denied = []string{"srv__echo", privateScope}
				}
				f.SetKeyAuth(&testKeyAuth{keys: map[string]struct{ allowed, denied []string }{privateScope: key}})
				headers["Authorization"] = "Bearer " + privateScope
				f.session = initializeSessionWith(t, f.Server, headers)
			case "request-header":
				headers[HeaderMCPAllowTools] = privateScope
			case "callback-claim":
				f.principal.Kind = PrincipalCallback
				f.principal.AllowedTools = []string{privateScope}
			case "policy-rule":
				f.SetDeps(Deps{ToolPolicy: &fakePolicy{decide: func(*CallContext) PolicyDecision {
					return PolicyDecision{Effect: PolicyDeny, RuleID: "no-echo"}
				}}})
			}
			w := f.post(t, "", MethodToolsCall, ToolCallParams{Name: "srv__echo"}, headers)
			if w.Code != http.StatusOK {
				t.Fatalf("denial HTTP status = %d, want 200", w.Code)
			}
			if strings.Contains(w.Body.String(), privateScope) {
				t.Fatal("denial exposed the raw key or scope value")
			}
			requireDeniedMessage(t, decodeResponse(t, w), tc.rule, tc.vs, tc.want...)
		})
	}
}

func TestZeroToolRateDenialMessage(t *testing.T) {
	for _, tc := range []struct{ name, config, rule string }{
		{"per-key", `{"rpm_per_key":0}`, "budgets.rpm_per_key"},
		{"per-tool", `{"per_tool":{"mock/*":{"rpm":0}}}`, "budgets.per_tool.mock/*.rpm"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c := newChainServer(t)
			deps := *c.Deps()
			// A zero limit is a refusal before reading any shared state.
			deps.RateLimiter = NewToolLimits(nil)
			c.SetDeps(deps)
			c.hookObserver = func(h string, cc *CallContext) {
				if h == hookCheckRateLimit {
					fixture := w5bCall("org", tc.config)
					cc.OrgConfig, cc.VirtualServer, cc.Principal = fixture.OrgConfig, fixture.VirtualServer, fixture.Principal
				}
			}
			w := c.callTool(t)
			if w.Code != http.StatusOK || len(c.up.received()) != 0 {
				t.Fatalf("HTTP %d with %d upstream requests, want an in-band refusal before dispatch", w.Code, len(c.up.received()))
			}
			resp := decodeResponse(t, w)
			requireDeniedMessage(t, resp, tc.rule, "vs-review", tc.rule, "0 calls per minute",
				"An Owner or Admin can allow this tool in Gateway > MCP > Virtual servers", "Tool call limits")
			meta := denial(t, resp).Metadata.(map[string]any)
			if meta["reason"] != "rate_limit_zero" {
				t.Errorf("zero-limit metadata = %v, want reason rate_limit_zero", meta)
			}
			var result any
			if err := json.Unmarshal(resp.Result, &result); err != nil {
				t.Fatal(err)
			}
			if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Denial", result); len(errs) > 0 {
				t.Fatalf("zero-limit denial breaks mcp-denial-v1: %v", errs)
			}
		})
	}
}

func TestLegacyKeyDenialMessage(t *testing.T) {
	for _, tc := range []struct {
		name            string
		allowed, denied []string
		rule, remedy    string
	}{
		{"allow-list", []string{"srv_other"}, nil, "key.mcp_allowed_tools", "ask the gateway operator to add the tool to the key's allow list"},
		{"deny-list", nil, []string{"srv_echo"}, "key.mcp_denied_tools", "ask the gateway operator to remove the tool from the key's deny list"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newVSFixture(t, "")
			f.Registry().SetStaticOrg(f.principal.OrgID)
			registerTools(f.Server, "srv", "echo")
			f.SetKeyAuth(&testKeyAuth{keys: map[string]struct {
				allowed []string
				denied  []string
			}{"restricted": {allowed: tc.allowed, denied: tc.denied}}})
			auth := map[string]string{"Authorization": "Bearer restricted"}
			f.session = initializeSessionWith(t, f.Server, auth)

			w := f.post(t, "", MethodToolsCall, ToolCallParams{Name: "srv_echo"}, auth)
			resp := decodeResponse(t, w)
			if w.Code != http.StatusOK || resp.Error == nil || resp.Error.Code != ErrCodeInvalidRequest || resp.Error.Data != nil {
				t.Fatalf("legacy key denial = HTTP %d %s, want HTTP 200 with a JSON-RPC invalid-request error and no data", w.Code, w.Body)
			}
			for _, want := range []string{tc.rule, "not in the Console's key editor", tc.remedy} {
				if !strings.Contains(resp.Error.Message, want) {
					t.Errorf("legacy key denial message = %q, missing %q", resp.Error.Message, want)
				}
			}
		})
	}
}

// Keep the golden and its intentionally invalid execution variant aligned with
// the gateway's wording in both the typed error and the plain-text part.
func TestToolDeniedFixtureMessages(t *testing.T) {
	const rule = "access.rules[0]"
	want := toolDeniedMessage("github__create_issue", rule)
	for _, file := range []string{"results/tool_denied.json", "forbidden/denial.executed-true.json"} {
		t.Run(file, func(t *testing.T) {
			data, err := os.ReadFile(filepath.Join("..", "..", "scripts", "scenarios", "fixtures", "omega-ee-attach", file))
			if err != nil {
				t.Fatal(err)
			}
			var fixture struct{ Body Message }
			if err := json.Unmarshal(data, &fixture); err != nil {
				t.Fatal(err)
			}
			requireDeniedMessage(t, &fixture.Body, rule, "vs_01K7CN5EEAGENTM0DE00000001")
			if got := denial(t, &fixture.Body).Message; got != want {
				t.Errorf("fixture tool_denied message = %q, want %q", got, want)
			}
		})
	}
}

// Check both places MCP clients read: the typed error and the plain-text part.
func requireDeniedMessage(t *testing.T, resp *Message, rule, vs string, fragments ...string) {
	t.Helper()
	requireDenied(t, resp, rule, vs)
	obj := denial(t, resp)
	for _, want := range fragments {
		if !strings.Contains(obj.Message, want) {
			t.Errorf("tool_denied message = %q, missing %q", obj.Message, want)
		}
	}
	var res ToolCallResult
	if err := json.Unmarshal(resp.Result, &res); err != nil {
		t.Fatal(err)
	}
	if len(res.Content) != 1 || res.Content[0].Text != obj.Message+" [tool_denied]" {
		t.Errorf("tool_denied content = %+v, want the same message as the typed error", res.Content)
	}
}

// The access remedies are pinned whole: the wide switch, the narrower
// virtual server fixes, and the rule number as the Deny rules tab shows it.
func TestToolDeniedAccessRemediesAreExact(t *testing.T) {
	for rule, want := range map[string]string{
		ruleAccessDefault: `Tool "srv__echo" was refused: the organization's MCP access default (access.default) is Deny. An Owner or Admin can allow this tool in Gateway > Settings > Deny rules by changing Default access under MCP access default to Allow, which opens every organization server to every key bound to no virtual server. To allow it more narrowly, in Gateway > MCP > Virtual servers turn on Organization default for a virtual server that serves this tool, or add this key under Who can use it on one (that limits the server to the keys named there).`,
		"access.rules[1]": `Tool "srv__echo" was refused: the virtual server access rule (access.rules[1]) blocks it. An Owner or Admin can allow this tool in Gateway > Settings > Deny rules by using Edit or Remove on rule #2 of this virtual server under MCP access rules, or give the caller access to another virtual server that serves this tool in Gateway > MCP > Virtual servers.`,
	} {
		if got := toolDeniedMessage("srv__echo", rule); got != want {
			t.Errorf("%s denial =\n%q\nwant\n%q", rule, got, want)
		}
	}
	if got := accessRuleLabel("access.rules[0]"); got != "#1" {
		t.Errorf("accessRuleLabel(access.rules[0]) = %q, want #1", got)
	}
}

// A denial points only at a place that can change the refusing rule: the
// Console's key editor has no MCP tool lists, the Guardrails tab does not
// enforce tool policy, a virtual server cannot widen a callback token, and
// access.default and access.rules[n] are edited in the Console (Deny rules,
// or a narrower fix on Virtual servers), never through the org-config API.
func TestToolDeniedMessageNamesNoPlaceThatCannotChangeTheRule(t *testing.T) {
	for rule, unwanted := range map[string][]string{
		ruleAccessDefault: {"org-config API"},
		"access.rules[0]": {"org-config API"},
		ruleKeyAllowed:    {"Gateway > API keys", "Owner or Admin can"},
		ruleKeyDenied:     {"Gateway > API keys", "Owner or Admin can"},
		ruleCallback:      {"Gateway > MCP > Virtual servers", "Owner or Admin can allow"},
		"policy:no-echo":  {"Guardrails", "Owner or Admin can allow"},
	} {
		msg := toolDeniedMessage("srv__echo", rule)
		for _, u := range unwanted {
			if strings.Contains(msg, u) {
				t.Errorf("%s denial = %q, must not contain %q", rule, msg, u)
			}
		}
	}
}
