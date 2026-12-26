package server

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/plugins/toolpolicy"
)

// This observes ordinary uncapped native requests, not positive CUA authority.
type nativeCompatPolicySpy struct {
	calls    int
	ordinary bool
}

func (*nativeCompatPolicySpy) Name() string  { return "native-compat-spy" }
func (*nativeCompatPolicySpy) Priority() int { return 61 }
func (s *nativeCompatPolicySpy) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	s.calls++
	_, native := rc.PassThrough.(models.NativeBody)
	s.ordinary = native && rc.Request == nil && !rc.Routing.ComputerUse.Required && rc.Agent.MaxCostUSD == nil && rc.Agent.BudgetUSD == nil && rc.Agent.BudgetRemainingUSD == nil && capbudget.RequestAdmission(rc) == nil
	return pipeline.ResultContinue()
}
func (*nativeCompatPolicySpy) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func nativeCompatGateway(t *testing.T, cfg config.ToolPolicyConfig) (*postBlockGateway, *upstreamCalls, *nativeCompatPolicySpy) {
	t.Helper()
	g, calls := newRequestCheckGateway(t, postBlockSetup{})
	h := g.srv.handlers
	if h.nativeCaps != nil || capbudget.CapsEnabled(h.tenantStore.Get(postBlockOrg)) {
		t.Fatal("ordinary native fixture unexpectedly has cap control")
	}
	spy := &nativeCompatPolicySpy{}
	// Keep the fixture's real authentication, route and provider implementations.
	// No guardrail is configured in this fixture; install the policy under test.
	h.engine = pipeline.NewEngine(authplugin.New(h.keyStore, true), toolpolicy.New(cfg, nil), spy)
	return g, calls, spy
}

func assertNativeCompatOutgoing(t *testing.T, g *postBlockGateway, calls *upstreamCalls, spy *nativeCompatPolicySpy, path, body, want string, refuse bool) {
	t.Helper()
	before, observed := calls.count(), spy.calls
	code, _ := g.do(t, path, body)
	if refuse {
		if code != 400 || calls.count() != before || spy.calls != observed {
			t.Fatal("invalid reference reached provider or failed outside policy")
		}
		return
	}
	if code != 200 || calls.count() != before+1 || spy.calls != observed+1 || !spy.ordinary {
		t.Fatalf("ordinary native request did not reach provider exactly once: status=%d", code)
	}
	calls.mu.Lock()
	got := calls.bodies[len(calls.bodies)-1]
	calls.mu.Unlock()
	if got != want {
		t.Fatal("actual outgoing native body lost shape or untouched bytes")
	}
}

func TestNativePolicyGeminiSingletonOutgoing(t *testing.T) {
	for _, strip := range []bool{false, true} {
		t.Run(fmt.Sprintf("strip=%t", strip), func(t *testing.T) {
			cfg := config.ToolPolicyConfig{Enabled: true, Allow: []string{"lookup"}, MaxToolsPerRequest: 1, DefaultAction: "strip"}
			if strip {
				cfg.Deny = []string{"lookup"}
			}
			g, calls, spy := nativeCompatGateway(t, cfg)
			for _, alias := range []string{"functionDeclarations", "function_declarations"} {
				for _, toolsArray := range []bool{false, true} {
					for _, declarationsArray := range []bool{false, true} {
						t.Run(fmt.Sprintf("%s/toolsArray=%t/declarationsArray=%t", alias, toolsArray, declarationsArray), func(t *testing.T) {
							decl := `{ "name":"lookup", "parameters":{"type":"object"} }`
							if declarationsArray {
								decl = "[" + decl + "]"
							}
							tools := `{"` + alias + `":` + decl + `}`
							if toolsArray {
								tools = "[" + tools + "]"
							}
							body := `{ "contents":[{"role":"user","parts":[{"text":"hello"}]}], "tools":` + tools + `, "opaque":{"n":1e+03,"s":"a"} }`
							want := body
							if strip {
								want = strings.Replace(body, ` "tools":`+tools+`,`, "", 1)
								if toolsArray {
									want = strings.Replace(body, tools, "[]", 1)
								}
							}
							assertNativeCompatOutgoing(t, g, calls, spy, "/v1beta/models/"+postBlockGemini+":generateContent", body, want, false)
						})
					}
				}
			}
		})
	}
}

func TestNativePolicyResponsesIncidentalOutgoing(t *testing.T) {
	g, calls, spy := nativeCompatGateway(t, config.ToolPolicyConfig{Enabled: true, Deny: []string{"drop"}, DefaultAction: "strip"})
	for _, tc := range []struct {
		name, input, selection string
		refuse                 bool
	}{
		{"input", `"drop"`, "", false},
		{"text", `[{"role":"user","content":[{"type":"input_text","text":"drop"}]}]`, "", false},
		{"removed-selection", `"drop"`, `,"tool_choice":{"type":"function","name":"drop"}`, true},
		{"unknown-selection", `"drop"`, `,"tool_choice":{"type":"future","name":"keep"}`, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := `{"model":"gpt-4o","input":` + tc.input + `,"tools":[{"type":"function","name":"keep"},{"type":"function","name":"drop"}],"opaque":{"name":"drop","text":"drop","n":1e+03}` + tc.selection + `}`
			want := strings.Replace(body, `,{"type":"function","name":"drop"}`, "", 1)
			assertNativeCompatOutgoing(t, g, calls, spy, "/v1/responses", body, want, tc.refuse)
		})
	}
}

// An agent that continues its last response sends only the result of the call. The
// gateway knows that response, so the policy can take the other tool out.
func TestNativePolicyContinuesAStoredResponse(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			g, calls, spy := nativeCompatGateway(t, config.ToolPolicyConfig{Enabled: true, Deny: []string{"drop"}, DefaultAction: "strip"})
			// A first answer, for the binding that the gateway gives this provider.
			code, answer := g.do(t, "/v1/responses", `{"model":"gpt-4o","input":"hi"}`)
			var first struct{ ID string }
			if json.Unmarshal([]byte(answer), &first) != nil || code != 200 {
				t.Fatalf("the first request -> %d %s", code, answer)
			}
			known := g.srv.handlers.responsesStore.Get(first.ID, postBlockOrg)
			if known == nil {
				t.Fatalf("the gateway does not keep %q", first.ID)
			}
			for id, name := range map[string]string{"resp_keep": "keep", "resp_drop": "drop"} {
				kept := `{"id":"` + id + `","output":[{"type":"function_call","id":"f1","call_id":"c1","name":"` + name + `","arguments":"{}"}]}`
				if !g.srv.handlers.responsesStore.PutBound(id, postBlockOrg, known.ContinuationBinding, []byte(kept)) {
					t.Fatal("the response is not stored")
				}
			}
			for id, refuse := range map[string]bool{"resp_keep": false, "resp_drop": true, "resp_unknown": true} {
				body := fmt.Sprintf(`{"model":"gpt-4o","stream":%t,"previous_response_id":%q,"input":[{"type":"function_call_output","call_id":"c1","output":"x"}],"tools":[{"type":"function","name":"keep"},{"type":"function","name":"drop"}]}`, stream, id)
				assertNativeCompatOutgoing(t, g, calls, spy, "/v1/responses", body, strings.Replace(body, `,{"type":"function","name":"drop"}`, "", 1), refuse)
			}
		})
	}
}

// A quick client continues a streamed answer at its last event, before the gateway
// keeps the body. The gateway waits for it, and only for one that is on its way.
func TestNativePolicyWaitsForAnAnswerOnItsWay(t *testing.T) {
	g, calls, spy := nativeCompatGateway(t, config.ToolPolicyConfig{Enabled: true, Deny: []string{"drop"}, DefaultAction: "strip"})
	code, answer := g.do(t, "/v1/responses", `{"model":"gpt-4o","input":"hi"}`)
	var first struct{ ID string }
	if json.Unmarshal([]byte(answer), &first) != nil || code != 200 {
		t.Fatalf("the first request -> %d %s", code, answer)
	}
	store := g.srv.handlers.responsesStore
	binding := store.Get(first.ID, postBlockOrg).ContinuationBinding
	if !store.PutBound("resp_quick", postBlockOrg, binding, nil) { // what a stream's first event leaves
		t.Fatal("the id is not recorded")
	}
	go func() {
		time.Sleep(60 * time.Millisecond)
		store.PutBound("resp_quick", postBlockOrg, binding, []byte(`{"id":"resp_quick","output":[{"type":"function_call","call_id":"c1","name":"keep","arguments":"{}"}]}`))
	}()
	body := func(id string) string {
		return fmt.Sprintf(`{"model":"gpt-4o","previous_response_id":%q,"input":[{"type":"function_call_output","call_id":"c1","output":"x"}],"tools":[{"type":"function","name":"keep"},{"type":"function","name":"drop"}]}`, id)
	}
	assertNativeCompatOutgoing(t, g, calls, spy, "/v1/responses", body("resp_quick"), strings.Replace(body("resp_quick"), `,{"type":"function","name":"drop"}`, "", 1), false)
	start := time.Now()
	assertNativeCompatOutgoing(t, g, calls, spy, "/v1/responses", body("resp_unknown"), "", true)
	if took := time.Since(start); took > keptResponseWait/2 {
		t.Errorf("the refusal for a response that nobody made took %s", took)
	}
}

// The provider calls the tools of an MCP server on its own. A name that the policy denies
// does not reach it, in the server's entry or beside it.
func TestNativePolicyKeepsADeniedToolOfAServerFromTheProvider(t *testing.T) {
	for _, stream := range []bool{false, true} {
		g, calls, spy := nativeCompatGateway(t, config.ToolPolicyConfig{Enabled: true, Deny: []string{"drop"}, DefaultAction: "strip"})
		body := func(more, input, tools string) string {
			return fmt.Sprintf(`{"model":"gpt-4o","stream":%t,%s"input":[{"role":"user","content":"hi"}%s],"tools":[{"type":"function","name":"keep"}%s]}`, stream, more, input, tools)
		}
		server := func(fields string) string {
			return `,{"type":"mcp","server_label":"files","server_url":"https://example.invalid"` + fields + `}`
		}
		for name, tc := range map[string]struct {
			sent, want string // want is "" for a request that is refused
		}{
			"one of two names":  {body("", "", server(`,"allowed_tools":["list","drop"]`)), body("", "", server(`,"allowed_tools":["list"]`))},
			"the only name":     {body("", "", server(`,"allowed_tools":["drop"]`)), body("", "", "")},
			"no name":           {body("", "", server("")), body("", "", server(""))},
			"chosen":            {body(`"tool_choice":{"type":"mcp","server_label":"files","name":"drop"},`, "", server("")), ""},
			"a call with a yes": {body("", `,{"type":"mcp_approval_request","id":"a1","server_label":"files","name":"drop","arguments":"{}"},{"type":"mcp_approval_response","approval_request_id":"a1","approve":true}`, server("")), ""},
		} {
			t.Run(fmt.Sprintf("%s/stream=%t", name, stream), func(t *testing.T) {
				assertNativeCompatOutgoing(t, g, calls, spy, "/v1/responses", tc.sent, tc.want, tc.want == "")
			})
		}
	}
}
