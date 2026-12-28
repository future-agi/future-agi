package server

import (
	"fmt"
	"net/http"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/blocklist"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
)

const definitionSecret = "AKIA" + "QZ7RT2MWX5VB3KNP"

// definitionPlace is a request with SECRET outside its messages' texts. sent
// names the place in the record when it goes out as it is; a description, which
// has none, is rewritten.
type definitionPlace struct{ name, path, body, sent string }

var chatDefinitionPlaces = func() []definitionPlace {
	chat := func(rest string) string {
		return `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]` + rest + `}`
	}
	tool := func(fn string) string {
		return chat(`,"tools":[{"type":"function","function":{"name":"lookup"}},{"type":"function","function":{` + fn + `}}]`)
	}
	param := func(schema string) string {
		return tool(`"name":"f","parameters":{"type":"object","properties":{"a":` + schema + `}}`)
	}
	places := []definitionPlace{
		{name: "tool description", body: tool(`"name":"f","description":"use SECRET now","parameters":{"type":"object"}`)},
		{name: "parameter description", body: param(`{"type":"string","description":"use SECRET now"}`)},
		{name: "response schema description", body: chat(`,"response_format":{"type":"json_schema","json_schema":{"name":"r","schema":{"type":"object","description":"use SECRET now"}}}`)},
		{name: "enum", body: param(`{"type":"string","enum":["SECRET"]}`), sent: "tool 2, parameter enum"},
		{name: "default", body: param(`{"type":"string","default":"SECRET"}`), sent: "tool 2, parameter default"},
		{name: "tool name", body: tool(`"name":"SECRET","parameters":{"type":"object"}`), sent: "tool 2, name"},
		{name: "custom tool name", body: chat(`,"tools":[{"type":"function","function":{"name":"lookup"}},{"type":"custom","custom":{"name":"SECRET"}}]`), sent: "tool 2, name"},
		{name: "custom tool description", body: chat(`,"tools":[{"type":"function","function":{"name":"lookup"}},{"type":"custom","custom":{"name":"f","description":"use SECRET now"}}]`), sent: "tool 2, description"},
		{name: "stop", body: chat(`,"stop":["SECRET"]`), sent: "stop"},
		{name: "metadata", body: chat(`,"metadata":{"k":"SECRET"}`), sent: "another field"},
	}
	for i := range places {
		places[i].path = "/v1/chat/completions"
	}
	return places
}()

// nativeDefinitionPlaces are requests passed through to a provider's own API.
var nativeDefinitionPlaces = func() (places []definitionPlace) {
	const described = `{"type":"object","properties":{"a":{"type":"string","description":"use SECRET now"}}}`
	const listed = `{"type":"object","properties":{"a":{"type":"string","enum":["SECRET"]}}}`
	for _, r := range []struct{ name, path, body, tool, params, rest string }{
		{"messages", "/v1/messages", `{"model":"` + postBlockClaude + `","max_tokens":9,"messages":[{"role":"user","content":"hi"}]REST}`,
			`,"tools":[{"name":"g","input_schema":{"type":"object"}},{"name":"f"FIELD}]`, "input_schema", `,"stop_sequences":["SECRET"]`},
		{"responses", "/v1/responses", `{"model":"gpt-4o","input":"hi"REST}`,
			`,"tools":[{"type":"web_search"},{"type":"function","name":"f"FIELD}]`, "parameters", ""},
		{"gemini", "/v1beta/models/" + postBlockGemini + ":generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]REST}`,
			`,"tools":[{"googleSearch":{}},{"functionDeclarations":[{"name":"f"FIELD}]}]`, "parameters", `,"generationConfig":{"stopSequences":["SECRET"]}`},
	} {
		body := func(rest string) string { return strings.Replace(r.body, "REST", rest, 1) }
		tool := func(field string) string { return body(strings.Replace(r.tool, "FIELD", field, 1)) }
		empty := `,"` + r.params + `":{"type":"object"}`
		places = append(places,
			definitionPlace{r.name + ", tool description", r.path, tool(`,"description":"use SECRET now"` + empty), ""},
			definitionPlace{r.name + ", parameter description", r.path, tool(`,"` + r.params + `":` + described), ""},
			definitionPlace{r.name + ", enum", r.path, tool(`,"` + r.params + `":` + listed), "tool 2, parameter enum"})
		if r.rest != "" {
			places = append(places, definitionPlace{r.name + ", stop", r.path, body(r.rest), "stop"})
		}
		if r.name == "responses" {
			places = append(places, definitionPlace{r.name + ", custom tool description", r.path, body(`,"tools":[{"type":"custom","name":"f","description":"use SECRET now"}]`), ""})
		}
		if r.name == "gemini" {
			places = append(places, definitionPlace{r.name + ", parameter description in JSON Schema", r.path, tool(`,"parametersJsonSchema":` + described), ""})
		}
	}
	return append(places, sentFieldPlaces...)
}()

// sentFieldPlaces are fields that go to the provider with a passed-through
// request and that a check that does not rewrite requests leaves unread.
var sentFieldPlaces = func() []definitionPlace {
	const node = `{"type":"object","description":"use SECRET now"}`
	const listed = `{"type":"object","properties":{"a":{"type":"string","enum":["SECRET"]}}}`
	messages := func(rest string) string {
		return `{"model":"` + postBlockClaude + `","max_tokens":9,"messages":[{"role":"user","content":"hi"}],` + rest + `}`
	}
	responses := func(format string) string {
		return `{"model":"gpt-4o","input":"hi","text":{"format":` + format + `}}`
	}
	return []definitionPlace{
		{"messages, output_config", "/v1/messages", messages(`"output_config":{"format":{"type":"json_schema","schema":` + node + `}}`), "response schema, description"},
		{"messages, output_config enum", "/v1/messages", messages(`"output_config":{"format":{"type":"json_schema","schema":` + listed + `}}`), "response schema, enum"},
		{"messages, output_format", "/v1/messages", messages(`"output_format":{"type":"json_schema","schema":` + node + `}`), "response schema, description"},
		{"gemini count, JSON Schema", "/v1beta/models/" + postBlockGemini + ":countTokens", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}],"tools":[{"functionDeclarations":[{"name":"f","parametersJsonSchema":` + node + `}]}]}`, "another field"},
		{"messages, stop beside a tool", "/v1/messages", messages(`"stop_sequences":["SECRET"],"tools":[{"name":"f","input_schema":{"type":"object"}}]`), "stop"},
		{"messages, stop beside thinking", "/v1/messages", messages(`"stop_sequences":["SECRET"],"thinking":{"type":"disabled"}`), "stop"},
		{"messages, stop beside service_tier", "/v1/messages", messages(`"stop_sequences":["SECRET"],"service_tier":"auto"`), "stop"},
		{"messages, metadata", "/v1/messages", messages(`"metadata":{"user_id":"SECRET"}`), "another field"},
		{"responses, response schema", "/v1/responses", responses(`{"type":"json_schema","name":"r","schema":` + node + `}`), "response schema, description"},
		{"responses, response schema enum", "/v1/responses", responses(`{"type":"json_schema","name":"r","schema":` + listed + `}`), "response schema, enum"},
		{"responses, format that is no object", "/v1/responses", responses(`["SECRET"]`), "response schema, another field"},
	}
}()

// unwrittenPlaces are texts of the input that a check that blocks reads and that a
// rewrite does not reach.
var unwrittenPlaces = func() (places []definitionPlace) {
	for _, p := range []struct{ name, item string }{
		{"approval request, arguments", `{"type":"mcp_approval_request","id":"a","server_label":"m","name":"f","arguments":"{\"a\":\"SECRET\"}"}`},
		{"approval request, arguments as an object", `{"type":"mcp_approval_request","id":"a","server_label":"m","name":"f","arguments":{"text":"SECRET"}}`},
		{"MCP output, error", `{"type":"mcp_call_output","id":"i","name":"f","output":"ok","error":"SECRET"}`},
		{"listed tools, error", `{"type":"mcp_list_tools","server_label":"m","tools":[],"error":"SECRET"}`},
		{"listed tool, name", `{"type":"mcp_list_tools","server_label":"m","tools":[{"name":"SECRET"}]}`},
		{"listed tool, description", `{"type":"mcp_list_tools","server_label":"m","tools":[{"name":"e"},{"name":"f","description":"SECRET"}]}`},
		{"listed tool, schema", `{"type":"mcp_list_tools","server_label":"m","tools":[{"name":"f","input_schema":{"properties":{"a":{"enum":["SECRET"]}}}}]}`},
		{"reasoning, content", `{"type":"reasoning","id":"r","summary":[],"content":[{"type":"reasoning_text","text":"SECRET"}]}`},
		{"item reference, content", `{"type":"item_reference","id":"r","content":"SECRET"}`},
		{"call, content", `{"type":"custom_tool_call","call_id":"c","name":"f","input":"a","content":"SECRET"}`},
		{"call output, content", `{"type":"custom_tool_call_output","call_id":"c","output":"a","content":"SECRET"}`},
	} {
		places = append(places, definitionPlace{"responses, " + p.name, "/v1/responses",
			`{"model":"gpt-4o","input":[{"role":"user","content":"hi"},` + p.item + `]}`, "another field"})
	}
	for _, part := range []string{
		`"text":"SECRET","thought":true`,
		`"executableCode":{"language":"PYTHON","code":"SECRET"}`, `"executable_code":{"language":"PYTHON","code":"SECRET"}`,
		`"fileData":{"mimeType":"application/pdf","fileUri":"https://a.example/SECRET"}`, `"file_data":{"mime_type":"application/pdf","file_uri":"https://a.example/SECRET"}`,
		`"functionResponse":{"name":"f","response":{},"parts":[{"fileData":{"mimeType":"image/png","fileUri":"https://a.example/SECRET"}}]}`,
	} {
		places = append(places, definitionPlace{"gemini, " + part, "/v1beta/models/" + postBlockGemini + ":generateContent",
			`{"contents":[{"role":"model","parts":[{` + part + `}]},{"role":"user","parts":[{"text":"hi"}]}]}`, "another field"})
	}
	return places
}()

// geminiSchemaPlaces are the response schema's names in a Gemini request, and the
// places in one that has no projection for a check that blocks, since its tools are
// one object and not a list.
var geminiSchemaPlaces = func() (places []definitionPlace) {
	for _, p := range []struct{ name, config, rest, sent string }{
		{"stop", `"stopSequences":["SECRET"]`, "", "stop"},
		{"stop_sequences", `"stop_sequences":["SECRET"]`, "", "stop"},
		{"schema", `"responseSchema":{"type":"OBJECT","description":"use SECRET now"}`, "", "response schema, description"},
		{"schema enum", `"responseJsonSchema":{"enum":["SECRET"]}`, "", "response schema, enum"},
		{"another setting", `"speechConfig":{"languageCode":"SECRET"}`, "", "another field"},
		{"labels", "", `,"labels":{"a":"SECRET"}`, "another field"},
		{"a tool of the provider", "", `,"tools":{"fileSearch":{"metadataFilter":"SECRET"}}`, "another field"},
		{"a declaration's response", "", `,"tools":{"functionDeclarations":[{"name":"f","response":{"description":"SECRET"}}]}`, "another field"},
		{"another field of a part", "", `,"contents":[{"role":"user","parts":[{"text":"hi","partMetadata":{"a":"SECRET"}}]}]`, "another field"},
	} {
		if !strings.Contains(p.rest, `"tools"`) {
			p.rest += `,"tools":{"googleSearch":{}}`
		}
		if !strings.Contains(p.rest, `"contents"`) {
			p.rest += `,"contents":[{"role":"user","parts":[{"text":"hi"}]}]`
		}
		places = append(places, definitionPlace{"gemini with no projection, " + p.name, "/v1beta/models/" + postBlockGemini + ":generateContent",
			`{"generationConfig":{` + p.config + `}` + p.rest + `}`, p.sent})
	}
	for _, field := range []string{"responseSchema", "response_schema", "responseJsonSchema", "response_json_schema"} {
		places = append(places, definitionPlace{"gemini, " + field, "/v1beta/models/" + postBlockGemini + ":generateContent",
			`{"contents":[{"role":"user","parts":[{"text":"hi"}]}],"generationConfig":{"responseMimeType":"application/json","` + field + `":{"type":"object","description":"use SECRET now"}}}`, "response schema, description"})
	}
	return places
}()

var definitionModes = []struct {
	name, action string
	cfg          map[string]any
	mask         string
}{
	{"redact", "redact", nil, "[REDACTED:aws_access_key]"},
	{"own mask", "warn", map[string]any{"remediation": "mask"}, "***"},
	{"own mask, block", "block", map[string]any{"remediation": "mask"}, "***"},
	{"own mask, log", "log", map[string]any{"remediation": "mask"}, "***"},
}

// definitionGateway runs check name, as a rule of the gateway, an
// organization's check or a key policy's.
func definitionGateway(t *testing.T, where, name, action string, cfg map[string]any, g guardrails.Guardrail) *rf17Gateway {
	if where == "key policy" {
		return keyCheckGateway(t, name, action, cfg, g)
	}
	s := postBlockSetup{requestAction: action, requestConfig: cfg, checks: map[string]guardrails.Guardrail{name: g}}
	if where == "rule" {
		s.requestRule = name
	} else {
		s.orgRequestCheck = name
	}
	return newRF17Gateway(t, s)
}

// refused says that the check refuses p's request whatever it holds: a key
// policy that blocks does so with every tool and response schema, and with a field
// that its projection has no place for.
func (p definitionPlace) refused(where, action string) bool {
	unsupported := func(field string) bool { return strings.Contains(p.body, `"`+field+`"`) }
	return where == "key policy" && action == "block" &&
		(slices.ContainsFunc([]string{"tools", "thinking", "service_tier"}, unsupported) || p.sent != "stop" && p.sent != "another field")
}

func (p definitionPlace) send(t *testing.T, g *rf17Gateway, text string) (sent string) {
	t.Helper()
	body := strings.ReplaceAll(p.body, "SECRET", text)
	code, reply := g.send(t, postBlockKey, otherAPISurface{path: p.path, body: func(string) string { return body }}, "", nil)
	if code != http.StatusOK || g.providerCalls() != 1 {
		t.Fatalf("status %d, provider calls %d, want 200 and 1: %s", code, g.providerCalls(), reply)
	}
	return g.calls.bodies[0]
}

// A check that rewrites requests takes a secret out of the descriptions the
// provider gets. With the action redact, a secret in any place outside the
// messages that is sent as it is refuses the request with 403
// remediation_unavailable; with action block and a check's own remediation,
// the places read without a rewrite refuse it with 403 content_blocked. Under
// warn or log with a check's own remediation, the request goes out as it is
// and the log says where the secret is, never what it is.
func TestSecretDetection_RewritesDescriptionsAndRecordsTheRest(t *testing.T) {
	for _, p := range slices.Concat(chatDefinitionPlaces, nativeDefinitionPlaces, geminiSchemaPlaces) {
		for _, m := range definitionModes {
			for _, where := range []string{"rule", "organization", "key policy"} {
				if p.refused(where, m.action) {
					continue
				}
				t.Run(strings.Join([]string{p.name, m.name, where}, "/"), func(t *testing.T) {
					g := definitionGateway(t, where, "secret-detection", m.action, m.cfg, secrets.New(m.cfg))
					refusedCode := ""
					if p.sent != "" && m.name == "redact" {
						refusedCode = "remediation_unavailable"
					} else if p.sent != "" && m.name == "own mask, block" && (slices.ContainsFunc(chatDefinitionPlaces, func(c definitionPlace) bool { return c.name == p.name && c.sent != "" }) ||
						slices.Contains([]string{
							"messages, enum", "messages, stop", "responses, enum", "gemini, enum", "gemini, stop",
							"gemini, responseSchema", "gemini, response_schema", "gemini, responseJsonSchema", "gemini, response_json_schema",
						}, p.name)) {
						refusedCode = "content_blocked"
					}
					if refusedCode != "" {
						body := strings.ReplaceAll(p.body, "SECRET", definitionSecret)
						code, reply := g.send(t, postBlockKey, otherAPISurface{path: p.path, body: func(string) string { return body }}, "", nil)
						if code != http.StatusForbidden || g.providerCalls() != 0 || !strings.Contains(reply, refusedCode) {
							t.Fatalf("status %d, provider calls %d, want 403 %s and none: %s", code, g.providerCalls(), refusedCode, reply)
						}
						return
					}
					sent := p.send(t, g, definitionSecret)
					if got := strings.Contains(sent, definitionSecret); got != (p.sent != "") {
						t.Errorf("the provider got the secret: %v, want %v: %s", got, p.sent != "", sent)
					}
					if p.sent == "" && !strings.Contains(sent, "use "+m.mask+" now") {
						t.Errorf("sent %s, want the secret as %s", sent, m.mask)
					}
					entry := g.entry(t)
					record := fmt.Sprint(entry["guardrail_results"])
					outcome := map[bool]string{true: "redacted", false: "logged"}[p.sent == ""]
					if p.sent != "" && m.action == "warn" {
						outcome = "warned"
					}
					if fmt.Sprint(entry["guardrail_triggered"]) != "true" || !strings.Contains(record, "outcome:"+outcome) || p.sent != "" && !strings.Contains(record, "(1 found); sent unchanged: "+p.sent) {
						t.Errorf("record %s, want outcome %s and the place %q", record, outcome, p.sent)
					}
					if all := fmt.Sprint(entry["guardrail_results"], entry["guardrail_warnings"]); strings.Contains(all, "AKIA") || strings.Contains(all, "3KNP") {
						t.Errorf("the record holds a piece of the secret: %s", all)
					}
				})
			}
		}
	}
}

// A text of the input that a rewrite does not reach refuses the request under
// block (content_blocked), under redact (remediation_unavailable), and under a
// key policy. With warn or log and a check's own remediation, it goes out as
// it is on rules and organization checks and the log says so.
func TestSecretDetection_RecordsATextThatARewriteDoesNotReach(t *testing.T) {
	refuses := func(t *testing.T, g *rf17Gateway, p definitionPlace, wantCode string) {
		t.Helper()
		body := strings.ReplaceAll(p.body, "SECRET", definitionSecret)
		code, reply := g.send(t, postBlockKey, otherAPISurface{path: p.path, body: func(string) string { return body }}, "", nil)
		if code != http.StatusForbidden || g.providerCalls() != 0 || wantCode != "" && !strings.Contains(reply, wantCode) {
			t.Errorf("status %d, provider calls %d, want 403 %s and none: %s", code, g.providerCalls(), wantCode, reply)
		}
	}
	for _, p := range unwrittenPlaces {
		for _, where := range []string{"rule", "organization", "key policy"} {
			t.Run(p.name+"/"+where, func(t *testing.T) {
				refuses(t, definitionGateway(t, where, "secret-detection", "block", nil, secrets.New(nil)), p, "")
				for _, m := range definitionModes {
					g := definitionGateway(t, where, "secret-detection", m.action, m.cfg, secrets.New(m.cfg))
					if m.name == "redact" {
						refuses(t, g, p, "remediation_unavailable")
						continue
					}
					if m.name == "own mask, block" {
						wantCode := "content_blocked"
						if where == "key policy" {
							wantCode = ""
						}
						refuses(t, g, p, wantCode)
						continue
					}
					if where == "key policy" {
						refuses(t, g, p, "")
						continue
					}
					if sent := p.send(t, g, definitionSecret); !strings.Contains(sent, definitionSecret) {
						t.Errorf("%s: sent %s", m.name, sent)
					}
					entry := g.entry(t)
					record := fmt.Sprint(entry["guardrail_results"], entry["guardrail_warnings"])
					if !strings.Contains(record, "(1 found); sent unchanged: "+p.sent) || strings.Contains(record, "outcome:redacted") || strings.Contains(record, "AKIA") {
						t.Errorf("%s: record %s", m.name, record)
					}
				}
			})
		}
	}
}

// A secret in a message is rewritten whatever else holds it under a check's
// own remediation, and a place that is sent as it is does not read as
// redacted. With the action redact, the sent place refuses the request with
// 403 remediation_unavailable.
func TestSecretDetection_AMessageAndAPlaceThatIsSent(t *testing.T) {
	p := chatDefinitionPlaces[3]
	p.body = strings.Replace(p.body, `"hi"`, `"my SECRET"`, 1)
	for _, m := range definitionModes {
		if m.action == "block" {
			continue // the message refuses the request
		}
		for _, where := range []string{"rule", "organization", "key policy"} {
			g := definitionGateway(t, where, "secret-detection", m.action, m.cfg, secrets.New(m.cfg))
			if m.name == "redact" {
				body := strings.ReplaceAll(p.body, "SECRET", definitionSecret)
				code, reply := g.send(t, postBlockKey, otherAPISurface{path: p.path, body: func(string) string { return body }}, "", nil)
				if code != http.StatusForbidden || g.providerCalls() != 0 || !strings.Contains(reply, "remediation_unavailable") {
					t.Errorf("%s, %s: status %d, provider calls %d, want 403 remediation_unavailable and none: %s", m.name, where, code, g.providerCalls(), reply)
				}
				continue
			}
			sent := p.send(t, g, definitionSecret)
			if strings.Count(sent, definitionSecret) != 1 || !strings.Contains(sent, `"my `+m.mask+`"`) {
				t.Errorf("%s, %s: sent %s", m.name, where, sent)
			}
			if record := fmt.Sprint(g.entry(t)["guardrail_results"]); !strings.Contains(record, "outcome:redacted") || !strings.Contains(record, "sent unchanged: "+p.sent) {
				t.Errorf("%s, %s: record %s", m.name, where, record)
			}
		}
	}
}

// A key policy's check confirms that what it takes out of the request is not in
// the body sent. A secret it takes out of a description does not stand for the
// same secret in a text that it cannot write, and does not refuse a request
// whose texts are all written.
func TestSecretDetection_AKeyPolicyConfirmsTextsApartFromDescriptions(t *testing.T) {
	const tool = `,"tools":[{"type":"function","name":"f","description":"use SECRET now","parameters":{"type":"object","properties":{"a":{"description":"or SECRET"}}}}]}`
	const user = `{"model":"gpt-4o","input":[{"role":"user","content":"my SECRET"}`
	for _, m := range definitionModes {
		if m.action == "block" {
			continue // the message refuses the request
		}
		written := definitionPlace{path: "/v1/responses", body: user + `]` + tool}
		if sent := written.send(t, definitionGateway(t, "key policy", "secret-detection", m.action, m.cfg, secrets.New(m.cfg)), definitionSecret); strings.Contains(sent, definitionSecret) || strings.Count(sent, m.mask) != 3 {
			t.Errorf("%s: sent %s, want the three secrets as %s", m.name, sent, m.mask)
		}
		// The check reads a listed-tools error and the body's rewrite cannot reach it.
		body := strings.ReplaceAll(user+`,{"type":"mcp_list_tools","server_label":"m","tools":[],"error":"SECRET"}]`+tool, "SECRET", definitionSecret)
		g := definitionGateway(t, "key policy", "secret-detection", m.action, m.cfg, secrets.New(m.cfg))
		code, reply := g.send(t, postBlockKey, otherAPISurface{path: "/v1/responses", body: func(string) string { return body }}, "", nil)
		if code != http.StatusForbidden || g.providerCalls() != 0 {
			t.Errorf("%s: status %d, provider calls %d, want 403 and none: %s", m.name, code, g.providerCalls(), reply)
		}
	}
}

// The other bytes of a tool and of a response schema stay as the caller wrote
// them when one description is rewritten.
func TestSecretDetection_LeavesTheRestOfATool(t *testing.T) {
	const params = `{"type":"object","properties":{"b":{"enum":["<a>","&"],"description":"SECRET"},"a":{"minimum":1.50}},"required":["b"]}`
	p := definitionPlace{path: "/v1/chat/completions", body: `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}],"tools":[{"type":"function","function":{"name":"f","strict":true,"parameters":` + params + `}}]}`}
	for _, where := range []string{"rule", "organization", "key policy"} {
		plain := p.send(t, newRF17Gateway(t, postBlockSetup{}), "***")
		if sent := p.send(t, definitionGateway(t, where, "secret-detection", "redact", nil, secrets.New(nil)), definitionSecret); sent != strings.Replace(plain, "***", "[REDACTED:aws_access_key]", 1) {
			t.Errorf("%s: sent %s, want %s", where, sent, plain)
		}
	}
}

// A secret inside a deep response schema is still refused with 403
// remediation_unavailable under the action redact.
func TestSecretDetection_ADeepResponseSchemaIsServed(t *testing.T) {
	const depth = 100 // deeper than requestview.MaxDepth
	deep := strings.Repeat(`{"items":`, depth) + `{"description":"SECRET"}` + strings.Repeat("}", depth)
	for _, p := range []definitionPlace{
		{"messages", "/v1/messages", `{"model":"` + postBlockClaude + `","max_tokens":9,"messages":[{"role":"user","content":"hi"}],"output_config":{"format":{"schema":` + deep + `}}}`, ""},
		{"responses", "/v1/responses", `{"model":"gpt-4o","input":"hi","text":{"format":{"schema":` + deep + `}}}`, ""},
	} {
		for _, where := range []string{"rule", "organization", "key policy"} {
			g := definitionGateway(t, where, "secret-detection", "redact", nil, secrets.New(nil))
			body := strings.ReplaceAll(p.body, "SECRET", definitionSecret)
			code, reply := g.send(t, postBlockKey, otherAPISurface{path: p.path, body: func(string) string { return body }}, "", nil)
			if code != http.StatusForbidden || g.providerCalls() != 0 || !strings.Contains(reply, "remediation_unavailable") {
				t.Errorf("%s, %s: status %d, provider calls %d, want 403 remediation_unavailable and none: %s", p.name, where, code, g.providerCalls(), reply)
			}
		}
	}
}

// A check that does not rewrite requests, and every other check, leaves these
// fields unread: the request is served and its record holds no match.
func TestSecretDetection_OnlyARewriteReadsSentFields(t *testing.T) {
	words := map[string]any{"words": []any{definitionSecret}}
	mask := map[string]any{"words": []any{definitionSecret}, "remediation": "mask"}
	for _, tc := range []struct {
		name, action, text string
		cfg                map[string]any
		check              guardrails.Guardrail
	}{
		{"secret-detection", "block", definitionSecret, nil, secrets.New(nil)},
		{"secret-detection", "warn", definitionSecret, nil, secrets.New(nil)},
		{"secret-detection", "log", definitionSecret, nil, secrets.New(nil)},
		{"keyword-blocklist", "block", definitionSecret, words, blocklist.New(words)},
		{"keyword-blocklist", "redact", definitionSecret, mask, blocklist.New(mask)},
		{"pii-detection", "block", "123-45-6789", nil, pii.New(nil)},
		{"pii-detection", "redact", "123-45-6789", mask, pii.New(mask)},
	} {
		for _, p := range sentFieldPlaces {
			for _, where := range []string{"rule", "organization", "key policy"} {
				if p.refused(where, tc.action) {
					continue
				}
				g := definitionGateway(t, where, tc.name, tc.action, tc.cfg, tc.check)
				if sent := p.send(t, g, tc.text); !strings.Contains(sent, tc.text) {
					t.Errorf("%s %s, %s, %s: sent %s", tc.name, tc.action, p.name, where, sent)
				}
				// A key policy records that its check cannot read all of a request
				// with a response schema, whatever the schema holds.
				entry := g.entry(t)
				if record := fmt.Sprint(entry["guardrail_results"]); fmt.Sprint(entry["guardrail_triggered"]) == "true" && !strings.Contains(record, "guardrail_unavailable") {
					t.Errorf("%s %s, %s, %s: record %s, want no match", tc.name, tc.action, p.name, where, record)
				}
			}
		}
	}
}

// keyword-blocklist and pii-detection read the messages alone, whatever their
// action, so they leave a description as it is.
func TestSecretDetection_TheOtherChecksLeaveDescriptionsAlone(t *testing.T) {
	words := map[string]any{"words": []any{definitionSecret}, "remediation": "mask"}
	for name, g := range map[string]guardrails.Guardrail{"keyword-blocklist": blocklist.New(words), "pii-detection": pii.New(map[string]any{"remediation": "mask"})} {
		text := map[string]string{"keyword-blocklist": definitionSecret, "pii-detection": "123-45-6789"}[name]
		cfg := map[string]any{"remediation": "mask", "words": []any{definitionSecret}}
		sent := chatDefinitionPlaces[0].send(t, definitionGateway(t, "organization", name, "redact", cfg, g), text)
		if !strings.Contains(sent, "use "+text+" now") {
			t.Errorf("%s: sent %s", name, sent)
		}
	}
}
