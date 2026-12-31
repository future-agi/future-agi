package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/orgfactory"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The action redact beside other checks, and what a redaction says of itself.
// All values are synthetic.

type redactWithCheck struct {
	name, action string
	config       map[string]interface{}
}

// redactWithServer is a server whose checks come from source: one of
// redactAllSources, "org and key" for both, or "monitor", a key policy that
// only watches.
func redactWithServer(t *testing.T, source string, set []redactWithCheck) (*Server, *routeR2Wire, *runtimePolicyAudit) {
	t.Helper()
	wire := &routeR2Wire{}
	up := httptest.NewServer(wire)
	t.Cleanup(up.Close)
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "selected", Key: "sk-agentcc-nr-a", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-nr"}}}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "synthetic", APIFormat: "openai", Models: []string{"gpt-5.5"}}
	cfg.Providers["anthropic"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "synthetic", APIFormat: "anthropic", Models: []string{"claude-sonnet-5-5"}}
	cfg.Providers["gemini"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "synthetic", APIFormat: "gemini", Models: []string{"gemini-3.8-flash"}}
	cfg.Guardrails = config.GuardrailsConfig{Enabled: true, DefaultTimeout: 5 * time.Second}
	factory := orgfactory.New(nil)
	static := map[string]guardrails.Guardrail{}
	checks := map[string]*tenant.GuardrailCheck{}
	for _, c := range set {
		checks[c.name] = &tenant.GuardrailCheck{Enabled: true, Action: c.action, ConfidenceThreshold: 0.5, Config: c.config}
		if source == "config rule" {
			static[c.name] = factory(c.name, c.config)
			cfg.Guardrails.Rules = append(cfg.Guardrails.Rules, config.GuardrailRuleConfig{Name: c.name, Stage: "pre", Mode: "sync", Action: c.action, Threshold: 0.5})
		}
	}
	org := &tenant.GuardrailConfig{TimeoutMs: 5000}
	if source == "org" || source == "org and key" {
		org.Checks = checks
	}
	if mode := map[string]string{"key": "enforce", "org and key": "enforce", "monitor": "monitor"}[source]; mode != "" {
		org.KeyPolicies = []*tenant.KeyGuardrailPolicy{{ID: "redact", Name: "Redact", Mode: mode, KeyIDs: []string{"cfg_1"}, Checks: checks}}
	}
	store := tenant.NewStore()
	store.Set("org-nr", &tenant.OrgConfig{Guardrails: org})
	engine := guardrails.NewEngine(cfg.Guardrails, static)
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	audit := &runtimePolicyAudit{finalized: make(chan struct{}, 1)}
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true), guardrails.NewPlugin(engine, static, factory, nil, store), audit), keys, engine, nil, nil, testModelDBPtr(), store, nil)
	srv.handlers.SetCaptureStreamContent(false)
	srv.ready.Store(true)
	return srv, wire, audit
}

func redactEmails() []redactWithCheck {
	return []redactWithCheck{{"pii-detection", "redact", map[string]interface{}{"entities": []interface{}{"email"}}}}
}

func redactWord(word string) redactWithCheck {
	return redactWithCheck{"keyword-blocklist", "redact", map[string]interface{}{"words": []interface{}{word}}}
}

// Another check's redaction does not keep a check from the whole of what it
// matches: that is redacted, or the request is blocked.
func TestRedactAction_ACheckReadsWhatItMatchesWhole(t *testing.T) {
	const secret, address = "synth$", "synth.etic"
	noConfig := map[string]interface{}{}
	for name, tc := range map[string]struct {
		other          redactWithCheck
		check          string
		config         map[string]interface{}
		text, fragment string
	}{
		"a secret with a word in it":        {redactWord("password"), "secret-detection", noConfig, "my password=" + secret + "etic please", secret},
		"a secret with an address in it":    {redactEmails()[0], "secret-detection", noConfig, "use postgres://app:" + secret + "etic@db.example.com/x now", secret},
		"a secret, its check with a config": {redactEmails()[0], "secret-detection", map[string]interface{}{"remediation": "mask"}, "use postgres://app:" + secret + "etic@db.example.com/x now", secret},
		"an address with a word in it":      {redactWord("example"), "pii-detection", redactEmails()[0].config, "write to " + address + "@example.com today", address},
	} {
		for _, route := range []struct{ path, body string }{
			{"/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"$T"}]}`},
			{"/v1/responses", `{"model":"gpt-5.5","input":"$T"}`},
		} {
			for _, source := range redactAllSources {
				for _, action := range []string{"redact", "block"} {
					t.Run(name+route.path+"/"+source+"/"+action, func(t *testing.T) {
						srv, wire, _ := redactWithServer(t, source, []redactWithCheck{tc.other, {tc.check, action, tc.config}})
						w := nativeRedactSend(srv, route.path, strings.ReplaceAll(route.body, "$T", tc.text), "a")
						_, bodies := wire.snapshot()
						if action == "block" {
							if w.Code != http.StatusForbidden || len(bodies) != 0 {
								t.Fatalf("status=%d calls=%d, want 403 and no call: %s", w.Code, len(bodies), bodies)
							}
							return
						}
						if w.Code != http.StatusOK || len(bodies) != 1 {
							t.Fatalf("status=%d calls=%d: %s", w.Code, len(bodies), w.Body.String())
						}
						if strings.Contains(string(bodies[0]), tc.fragment) {
							t.Errorf("part of the match is sent: %s", bodies[0])
						}
					})
				}
			}
		}
	}
}

// A Monitor policy records what the same policy in Enforce mode would do.
func TestRedactAction_AMonitorPolicyReadsAMatchWhole(t *testing.T) {
	srv, wire, audit := redactWithServer(t, "monitor", []redactWithCheck{redactWord("password"), {"secret-detection", "block", map[string]interface{}{}}})
	w := nativeRedactSend(srv, "/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"my password=synth$etic please"}]}`, "a")
	if _, bodies := wire.snapshot(); w.Code != http.StatusOK || len(bodies) != 1 {
		t.Fatalf("status=%d calls=%d: %s", w.Code, len(bodies), w.Body.String())
	}
	results, _ := audit.snapshot()
	outcomes := map[string]string{}
	for _, r := range results {
		outcomes[r.Name] = r.Outcome
	}
	if outcomes["secret-detection"] != "would_block" || outcomes["keyword-blocklist"] != "would_redact" {
		t.Errorf("outcomes %v, want would_block and would_redact", outcomes)
	}
}

// A text of the request the checks do not read in the body is not sent
// because its value was redacted elsewhere, however the client writes it.
func TestRedactAction_AnUnreadTextIsRefusedWhateverElseHoldsItsValue(t *testing.T) {
	const unread = `{"type":"mcp_list_tools","server_label":"m","tools":[],"error":"do not mail alice@example.com"}`
	for name, body := range map[string]string{
		"an identical file search result": `{"model":"gpt-5.5","input":[{"role":"user","content":"hi"},{"type":"file_search_call","id":"fs","status":"completed","queries":["q"],"results":[{"file_id":"f","filename":"a.txt","score":0.9,"text":"alice@example.com"}]},{"type":"mcp_list_tools","server_label":"m","tools":[],"error":"alice@example.com"}]}`,
		"a file search result":            `{"model":"gpt-5.5","input":[{"role":"user","content":"hi"},{"type":"file_search_call","id":"fs","status":"completed","queries":["q"],"results":[{"file_id":"f","filename":"a.txt","score":0.9,"text":"owner alice@example.com"}]},` + unread + `]}`,
		"a prompt variable":               `{"model":"gpt-5.5","prompt":{"id":"p","variables":{"who":"alice@example.com"}},"input":[{"role":"user","content":"hi"},` + unread + `]}`,
		"an error in ASCII":               `{"model":"gpt-5.5","input":[{"role":"user","content":"hi"},` + strings.Replace(unread, "mail alice", `mail\u3001alice`, 1) + `]}`,
		"an error on two lines":           `{"model":"gpt-5.5","input":[{"role":"user","content":"hi"},` + strings.Replace(unread, "mail alice", `mail\nbob@example.com\nalice`, 1) + `]}`,
	} {
		for _, source := range redactAllSources {
			t.Run(name+"/"+source, func(t *testing.T) {
				srv, wire, _ := redactWithServer(t, source, redactEmails())
				w := nativeRedactSend(srv, "/v1/responses", body, "a")
				if _, bodies := wire.snapshot(); w.Code != http.StatusForbidden || len(bodies) != 0 {
					t.Fatalf("status=%d calls=%d, want 403 and no call: %s", w.Code, len(bodies), bodies)
				}
			})
		}
	}
}

// A shell call whose redacted value shares a token with a clean user message
// (such as "com" in a github.com URL) is redacted and forwarded, never
// falsely refused as an unwritten projection rewrite.
func TestRedactAction_ShellCallBesideLinkIsRedactedAndSent(t *testing.T) {
	const body = `{"model":"gpt-5.5","input":[{"role":"user","content":"see https://github.com/x/y"},{"type":"shell_call","call_id":"c1","action":{"commands":["git config user.email alice@example.com"]}}]}`
	for _, source := range redactAllSources {
		t.Run(source, func(t *testing.T) {
			srv, wire, _ := redactWithServer(t, source, redactEmails())
			w := nativeRedactSend(srv, "/v1/responses", body, "a")
			_, bodies := wire.snapshot()
			if w.Code != http.StatusOK || len(bodies) != 1 {
				t.Fatalf("status=%d calls=%d, want 200 and 1 call: %s %s", w.Code, len(bodies), w.Body.String(), bodies)
			}
			if strings.Contains(string(bodies[0]), "alice@example.com") {
				t.Errorf("redacted email still present in upstream body: %s", bodies[0])
			}
		})
	}
}

// A field the gateway does not rewrite is read with all of its strings when the
// checks read the field itself, as JSON or as lines beside others, although a
// text that is rewritten holds the same value.
func TestRedactAction_AnUnreadFieldIsReadWhole(t *testing.T) {
	const found = `{"type":"file_search_call","id":"fs","status":"completed","queries":["q"],"results":[{"file_id":"f","filename":"a.txt","score":0.9,"text":"owner alice@example.com"}]}`
	for name, items := range map[string]string{
		"an approval's arguments":              found + `,{"type":"mcp_approval_request","id":"a1","server_label":"m","name":"mail","arguments":"{\"to\":\"alice@example.com\"}"}`,
		"an approval's arguments as an object": found + `,{"type":"mcp_approval_request","id":"a1","server_label":"m","name":"mail","arguments":{"to": "alice@example.com"}}`,
		"the same JSON in a result and an error": strings.Replace(found, "owner alice@example.com", `{\"email\":\"alice@example.com\"}`, 1) +
			`,{"type":"mcp_list_tools","server_label":"m","tools":[],"error":"{\"email\":\"alice@example.com\"}"}`,
		"a listed tool's description on two lines": found + `,{"type":"mcp_list_tools","id":"l1","server_label":"m","tools":[{"name":"mail","description":"Mails the owner\nalice@example.com","input_schema":{"type":"object"}}]}`,
		"an error on two lines beside tools":       found + `,{"type":"mcp_list_tools","id":"l1","server_label":"m","tools":[{"name":"mail","input_schema":{"type":"object"}}],"error":"cannot mail\nalice@example.com"}`,
	} {
		for _, source := range redactAllSources {
			t.Run(name+"/"+source, func(t *testing.T) {
				srv, wire, _ := redactWithServer(t, source, redactEmails())
				w := nativeRedactSend(srv, "/v1/responses", `{"model":"gpt-5.5","input":[{"role":"user","content":"hi"},`+items+`]}`, "a")
				if _, bodies := wire.snapshot(); w.Code != http.StatusForbidden || len(bodies) != 0 {
					t.Fatalf("status=%d calls=%d, want 403 and no call: %s %s", w.Code, len(bodies), w.Body.String(), bodies)
				}
			})
		}
	}
}

// A setting of the request is no text of the conversation: a check that reads
// messages alone sends it as it is, although a line of a redacted message has
// its value.
func TestRedactAction_ASettingDoesNotRefuseARedactedMessage(t *testing.T) {
	const gemini = "/v1beta/models/gemini-3.8-flash:generateContent"
	for name, tc := range map[string]struct{ path, body, setting string }{
		"messages, metadata":     {"/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":16,"metadata":{"user_id":"alice@example.com"},"messages":[{"role":"user","content":"write to\nalice@example.com"}]}`, `{"user_id":"alice@example.com"}`},
		"gemini, labels":         {gemini, `{"contents":[{"role":"user","parts":[{"text":"write to\nalice@example.com"}]}],"labels":{"owner":"alice@example.com"}}`, `{"owner":"alice@example.com"}`},
		"gemini, a speech field": {gemini, `{"contents":[{"role":"user","parts":[{"text":"write to\nalice@example.com"}]}],"generationConfig":{"speechConfig":{"languageCode":"alice@example.com"}}}`, `{"languageCode":"alice@example.com"}`},
	} {
		for _, source := range redactAllSources {
			t.Run(name+"/"+source, func(t *testing.T) {
				srv, wire, _ := redactWithServer(t, source, redactEmails())
				w := nativeRedactSend(srv, tc.path, tc.body, "a")
				_, bodies := wire.snapshot()
				if w.Code != http.StatusOK || len(bodies) != 1 {
					t.Fatalf("status=%d calls=%d, want 200 and 1 call: %s %s", w.Code, len(bodies), w.Body.String(), bodies)
				}
				sent := string(bodies[0])
				if !strings.Contains(sent, `write to\n[REDACTED:email]`) || strings.Count(sent, "alice@example.com") != 1 || !strings.Contains(sent, tc.setting) {
					t.Errorf("sent %s, want the message redacted and %s as it is", sent, tc.setting)
				}
			})
		}
	}
}

// Stop sequences are texts of their own: one does not go on in the next, and
// the first does not go on from the last message.
func TestRedactAction_StopSequencesAreReadOneByOne(t *testing.T) {
	const gemini = "/v1beta/models/gemini-3.8-flash:generateContent"
	for name, tc := range map[string]struct{ path, body string }{
		"messages":                 {"/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":16,"stop_sequences":["Password:","Username:"],"messages":[{"role":"user","content":"hi"}]}`},
		"messages, after a prompt": {"/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":16,"stop_sequences":["Username:"],"messages":[{"role":"user","content":"Complete the form. Password:"}]}`},
		"gemini":                   {gemini, `{"contents":[{"role":"user","parts":[{"text":"hi"}]}],"generationConfig":{"stopSequences":["Password:","Username:"]}}`},
	} {
		for _, source := range redactAllSources {
			t.Run(name+"/"+source, func(t *testing.T) {
				srv, wire, _ := redactWithServer(t, source, []redactWithCheck{{"secret-detection", "redact", map[string]interface{}{}}})
				w := nativeRedactSend(srv, tc.path, tc.body, "a")
				_, bodies := wire.snapshot()
				if w.Code != http.StatusOK || len(bodies) != 1 || !strings.Contains(string(bodies[0]), `"Username:"`) {
					t.Fatalf("status=%d calls=%d, want 200 and the stop sequences sent: %s %s", w.Code, len(bodies), w.Body.String(), bodies)
				}
			})
		}
	}
}

// A patch beside a link, and a tool's answer that the client did not write as
// compact JSON, are redacted and sent.
func TestRedactAction_APatchAndASpacedToolAnswerAreRedactedAndSent(t *testing.T) {
	for name, tc := range map[string]struct{ path, body string }{
		"a patch beside a link":  {"/v1/responses", `{"model":"gpt-5.5","input":[{"role":"user","content":"see https://github.com/x/y"},{"type":"apply_patch_call","call_id":"c1","status":"completed","operation":{"type":"update_file","path":"owners.txt","diff":"owner alice@example.com"}}]}`},
		"a tool's spaced answer": {"/v1beta/models/gemini-3.8-flash:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]},{"role":"model","parts":[{"functionCall":{"name":"lookup","args":{"q":"x"}}}]},{"role":"user","parts":[{"functionResponse":{"name":"lookup","response":{ "owner" : "alice@example.com", "n" : 2 }}}]}]}`},
	} {
		for _, source := range redactAllSources {
			t.Run(name+"/"+source, func(t *testing.T) {
				srv, wire, _ := redactWithServer(t, source, redactEmails())
				w := nativeRedactSend(srv, tc.path, tc.body, "a")
				_, bodies := wire.snapshot()
				if w.Code != http.StatusOK || len(bodies) != 1 {
					t.Fatalf("status=%d calls=%d, want 200 and 1 call: %s %s", w.Code, len(bodies), w.Body.String(), bodies)
				}
				if sent := string(bodies[0]); strings.Contains(sent, "alice@example.com") || !strings.Contains(sent, "[REDACTED:email]") {
					t.Errorf("sent %s, want the address redacted", sent)
				}
			})
		}
	}
}

// A secret in a field the gateway does not rewrite refuses the request beside
// a picture as well.
func TestRedactAction_ASecretInAFieldIsRefusedBesideAPicture(t *testing.T) {
	const body = `{"model":"gpt-5.5","metadata":{"note":"my password=synthetic-value"},"input":[{"role":"user","content":[{"type":"input_text","text":"hi"},{"type":"input_image","image_url":"https://example.invalid/a.png"}]}]}`
	for _, source := range redactAllSources {
		t.Run(source, func(t *testing.T) {
			srv, wire, _ := redactWithServer(t, source, []redactWithCheck{{"secret-detection", "redact", map[string]interface{}{}}})
			w := nativeRedactSend(srv, "/v1/responses", body, "a")
			if _, bodies := wire.snapshot(); w.Code != http.StatusForbidden || len(bodies) != 0 {
				t.Fatalf("status=%d calls=%d, want 403 and no call: %s", w.Code, len(bodies), bodies)
			}
		})
	}
}

// A short match is redacted in every text the gateway rewrites, and refuses
// the request in one it does not, whatever is read beside it.
func TestRedactAction_AShortMatchIsRedactedOrRefused(t *testing.T) {
	const gemini = "/v1beta/models/gemini-3.8-flash:generateContent"
	for name, tc := range map[string]struct {
		path, body string
		want       int
	}{
		"an approval's reason":           {"/v1/responses", `{"model":"gpt-5.5","input":[{"role":"user","content":"hi"},{"type":"mcp_approval_response","approval_request_id":"a1","approve":false,"reason":"ask acme first"}]}`, http.StatusOK},
		"a listed tool's error":          {"/v1/responses", `{"model":"gpt-5.5","input":[{"role":"user","content":"hi"},{"type":"mcp_list_tools","server_label":"m","tools":[],"error":"ask acme first"}]}`, http.StatusForbidden},
		"a listed tool's description":    {"/v1/responses", `{"model":"gpt-5.5","input":[{"role":"user","content":"hi"},{"type":"mcp_list_tools","id":"l1","server_label":"s","tools":[{"name":"first","description":"Looks up","input_schema":{"type":"object"}},{"name":"second","description":"Mails acme","input_schema":{"type":"object"}}]}]}`, http.StatusForbidden},
		"code beside other parts":        {gemini, `{"contents":[{"role":"user","parts":[{"text":"hi"}]},{"role":"model","parts":[{"text":"Running it"},{"executableCode":{"language":"PYTHON","code":"print('acme')"}},{"codeExecutionResult":{"outcome":"OUTCOME_OK","output":"acme"}}]}]}`, http.StatusForbidden},
		"a text file sent inline":        {gemini, `{"contents":[{"role":"user","parts":[{"text":"read it"},{"inlineData":{"mimeType":"text/plain","data":"YXNrIGFjbWUgZmlyc3Q="}}]}]}`, http.StatusForbidden},
		"a code run's log and picture":   {"/v1/responses", `{"model":"gpt-5.5","user":"acme-1","input":[{"role":"user","content":"hi"},{"type":"code_interpreter_call","id":"c1","code":"run()","outputs":[{"type":"logs","logs":"sent to acme"},{"type":"image","url":"https://example.invalid/a.png"}]}]}`, http.StatusOK},
		"two parts of a turn":            {gemini, `{"contents":[{"role":"user","parts":[{"text":"ask acme first"},{"text":"then me"}]}]}`, http.StatusOK},
		"a text and the end user's name": {"/v1/responses", `{"model":"gpt-5.5","user":"acme","input":"ask acme first"}`, http.StatusOK},
	} {
		for _, source := range append([]string{"org and key"}, redactAllSources...) {
			t.Run(name+"/"+source, func(t *testing.T) {
				srv, wire, _ := redactWithServer(t, source, []redactWithCheck{redactWord("acme")})
				w := nativeRedactSend(srv, tc.path, tc.body, "a")
				_, bodies := wire.snapshot()
				if w.Code != tc.want || len(bodies) != map[int]int{http.StatusOK: 1}[tc.want] {
					t.Fatalf("status=%d calls=%d, want %d: %s %s", w.Code, len(bodies), tc.want, w.Body.String(), bodies)
				}
				if tc.want == http.StatusOK && !strings.Contains(string(bodies[0]), "[REDACTED:blocklist]") {
					t.Errorf("the match is sent: %s", bodies[0])
				}
			})
		}
	}
}

// Two values on lines of their own in a text the gateway does not rewrite
// refuse the request as one does.
func TestRedactAction_TwoUnreadValuesInARowAreRefused(t *testing.T) {
	const body = `{"model":"gpt-5.5","input":[{"role":"user","content":"hi"},{"type":"mcp_list_tools","id":"l1","server_label":"s","tools":[{"name":"mail","description":"Mails one of","input_schema":{"type":"object","properties":{"to":{"enum":["alice@example.com","bob@example.com"]}}}}]}]}`
	for _, source := range redactAllSources {
		t.Run(source, func(t *testing.T) {
			srv, wire, _ := redactWithServer(t, source, redactEmails())
			w := nativeRedactSend(srv, "/v1/responses", body, "a")
			if _, bodies := wire.snapshot(); w.Code != http.StatusForbidden || len(bodies) != 0 {
				t.Fatalf("status=%d calls=%d, want 403 and no call: %s", w.Code, len(bodies), bodies)
			}
		})
	}
}

// A check that redacts does so beside a check with a remediation as it does
// alone.
func TestRedactAction_BesideACheckWithARemediation(t *testing.T) {
	for name, tc := range map[string]struct {
		word, body string
		want       int
	}{
		"an approval's reason":           {"acme", `{"model":"gpt-5.5","input":[{"role":"user","content":"hi"},{"type":"mcp_approval_response","approval_request_id":"a1","approve":false,"reason":"a acme note"}]}`, http.StatusOK},
		"a listed tool's error":          {"acme", `{"model":"gpt-5.5","input":[{"role":"user","content":"hi"},{"type":"mcp_list_tools","server_label":"m","tools":[],"error":"ask acme first"}]}`, http.StatusForbidden},
		"a text and the end user's name": {"confidential", `{"model":"gpt-5.5","user":"confidential","input":"a confidential note"}`, http.StatusOK},
	} {
		for _, source := range redactAllSources {
			t.Run(name+"/"+source, func(t *testing.T) {
				mask := redactWithCheck{"pii-detection", "warn", map[string]interface{}{"entities": []interface{}{"email"}, "remediation": "mask"}}
				srv, wire, _ := redactWithServer(t, source, []redactWithCheck{redactWord(tc.word), mask})
				w := nativeRedactSend(srv, "/v1/responses", tc.body, "a")
				_, bodies := wire.snapshot()
				if w.Code != tc.want || len(bodies) != map[int]int{http.StatusOK: 1}[tc.want] {
					t.Fatalf("status=%d calls=%d, want %d: %s %s", w.Code, len(bodies), tc.want, w.Body.String(), bodies)
				}
				if tc.want == http.StatusOK && !strings.Contains(string(bodies[0]), "a [REDACTED:blocklist] note") {
					t.Errorf("the match is sent: %s", bodies[0])
				}
			})
		}
	}
}

// A field no check reads does not refuse the request, and the request log
// says that the body was redacted, once when two sources ask for it.
func TestRedactAction_RecordsTheRedactionOfTheBodySent(t *testing.T) {
	for name, body := range map[string]string{
		"the end user's ID": `{"model":"gpt-5.5","user":"alice@example.com","input":"I am alice@example.com"}`,
		"a picture":         `{"model":"gpt-5.5","input":[{"role":"user","content":[{"type":"input_text","text":"I am alice@example.com"},{"type":"input_image","image_url":"https://example.invalid/a.png"}]}]}`,
	} {
		for _, source := range append([]string{"org and key"}, redactAllSources...) {
			t.Run(name+"/"+source, func(t *testing.T) {
				srv, wire, audit := redactWithServer(t, source, redactEmails())
				w := nativeRedactSend(srv, "/v1/responses", body, "a")
				_, bodies := wire.snapshot()
				if w.Code != http.StatusOK || len(bodies) != 1 || !strings.Contains(string(bodies[0]), "I am [REDACTED:email]") {
					t.Fatalf("status=%d calls=%d: %s %s", w.Code, len(bodies), w.Body.String(), bodies)
				}
				results, _ := audit.snapshot()
				if len(results) != 1 || results[0].Action != "redact" || results[0].Outcome != "redacted" || strings.Contains(results[0].Message, "unchanged") {
					t.Errorf("results %+v, want one redaction", results)
				}
			})
		}
	}
}
