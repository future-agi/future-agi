package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// These tests hold what key policies and an organization's checks decide on a request
// that goes to the provider as the caller wrote it, on each API that sends one so.

// nativeAPI is such an API. more is written after the body's own members.
type nativeAPI struct {
	name  string
	model string
	path  string // of a stream, when it has its own
	plain string
	text  string // the body around one text: stream, text, more
	image string // the same with a picture after the text
}

var nativeAPIs = []nativeAPI{
	{"messages", postBlockClaude, "/v1/messages", "/v1/messages",
		`{"model":"` + postBlockClaude + `", "max_tokens":16,"stream":%v,"messages":[{"role":"user","content":%q}]%s}`,
		`{"model":"` + postBlockClaude + `", "max_tokens":16,"stream":%v,"messages":[{"role":"user","content":[{"type":"text","text":%q},{"type":"image","source":{"type":"base64","media_type":"image/png","data":"iVBORw0KGgo="}}]}]%s}`},
	{"genai", postBlockGemini, "/v1beta/models/" + postBlockGemini + ":streamGenerateContent?alt=sse", "/v1beta/models/" + postBlockGemini + ":generateContent",
		`{"contents": [{"role":"user","parts":[{"text":%[2]q}]}]%[3]s}`,
		`{"contents": [{"role":"user","parts":[{"text":%[2]q},{"inlineData":{"mimeType":"image/png","data":"iVBORw0KGgo="}}]}]%[3]s}`},
	{"responses", "gpt-4o", "/v1/responses", "/v1/responses",
		`{"model":"gpt-4o", "stream":%v,"input":%q%s}`,
		`{"model":"gpt-4o", "stream":%v,"input":[{"role":"user","content":[{"type":"input_text","text":%q},{"type":"input_image","image_url":"data:image/png;base64,iVBORw0KGgo="}]}]%s}`},
}

func eachNativeAPI(t *testing.T, run func(t *testing.T, api nativeAPI, path string, stream bool)) {
	for _, api := range nativeAPIs {
		bothShapes(t, func(t *testing.T, stream bool) {
			path := api.plain
			if stream {
				path = api.path
			}
			t.Run(api.name, func(t *testing.T) { run(t, api, path, stream) })
		})
	}
}

// nativeGateway keeps each body that the provider got.
type nativeGateway struct {
	*postBlockGateway
	mu     sync.Mutex
	sent   []string
	during func() // runs once, while a call is at the provider
}

func newNativeGateway(t *testing.T, s postBlockSetup) *nativeGateway {
	t.Helper()
	g := &nativeGateway{}
	dialect := &dialectUpstream{reply: "an answer"}
	s.upstream = func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost { // the list of models, which the gateway asks for at the start
			return
		}
		body, _ := io.ReadAll(r.Body)
		g.mu.Lock()
		g.sent = append(g.sent, string(body))
		during := g.during
		g.during = nil
		g.mu.Unlock()
		if during != nil {
			during()
		}
		r.Body = io.NopCloser(bytes.NewReader(body))
		dialect.ServeHTTP(w, r)
	}
	g.postBlockGateway = newPostBlockGateway(t, s)
	return g
}

func (g *nativeGateway) bodies() []string {
	g.mu.Lock()
	defer g.mu.Unlock()
	return slices.Clone(g.sent)
}

// readsRequests is a check that keeps what it read, and refuses a text with "forbidden".
type readsRequests struct {
	stage guardrails.Stage
	mu    sync.Mutex
	read  []string
}

func (*readsRequests) Name() string              { return "reads-requests" }
func (c *readsRequests) Stage() guardrails.Stage { return c.stage }
func (c *readsRequests) Check(ctx context.Context, in *guardrails.CheckInput) *guardrails.CheckResult {
	c.mu.Lock()
	defer c.mu.Unlock()
	result := &guardrails.CheckResult{Pass: true}
	for i := range in.Request.Messages {
		text, _ := guardrails.MessageText(ctx, &in.Request.Messages[i])
		c.read = append(c.read, in.Request.Model+": "+text)
		if strings.Contains(text, "forbidden") {
			result = &guardrails.CheckResult{Score: 1}
		}
	}
	return result
}

func nativePolicy(mode, check, action string) []*tenant.KeyGuardrailPolicy {
	return []*tenant.KeyGuardrailPolicy{{ID: "p", Name: "P", Mode: mode, KeyIDs: []string{"cfg_1"},
		Checks: map[string]*tenant.GuardrailCheck{check: {Enabled: true, Action: action, ConfidenceThreshold: 0.1}}}}
}

// A key policy's decision, what the request's log says about it, and the bytes that the
// provider gets: the caller's own, unless the policy redacts.
func TestKeyPolicy_OnANativeRequest(t *testing.T) {
	const incomplete = "input contains content without a complete text projection"
	for _, tc := range []struct {
		mode, action string
		image        bool
		text         string
		code         int
		outcome      string // of the check, in the log
		message      string
		redacted     bool
	}{
		{mode: "", text: kpRedactEmail, code: 200},
		{mode: "", image: true, text: "hi", code: 200},
		{mode: "enforce", action: "block", text: "hi", code: 200},
		{mode: "enforce", action: "block", text: kpRedactEmail, code: 403, outcome: "blocked", message: "Detected PII"},
		{mode: "enforce", action: "block", image: true, text: "hi", code: 403, outcome: "blocked", message: incomplete},
		{mode: "enforce", action: "redact", text: "hi", code: 200},
		{mode: "enforce", action: "redact", text: kpRedactEmail, code: 200, outcome: "redacted", message: "Detected PII", redacted: true},
		{mode: "enforce", action: "redact", image: true, text: "hi", code: 200},
		{mode: "enforce", action: "log", text: kpRedactEmail, code: 200, outcome: "logged", message: "Detected PII"},
		{mode: "enforce", action: "log", image: true, text: "hi", code: 200, outcome: "logged", message: "guardrail_unavailable"},
		{mode: "monitor", action: "block", text: kpRedactEmail, code: 200, outcome: "would_block", message: "Detected PII"},
		{mode: "monitor", action: "block", image: true, text: "hi", code: 200, outcome: "logged", message: "guardrail_unavailable"},
		{mode: "monitor", action: "redact", text: kpRedactEmail, code: 200, outcome: "would_redact", message: "Detected PII"},
	} {
		t.Run(fmt.Sprintf("%s %s, picture %v, %s", tc.mode, tc.action, tc.image, tc.text), func(t *testing.T) {
			eachNativeAPI(t, func(t *testing.T, api nativeAPI, path string, stream bool) {
				var s postBlockSetup
				if tc.mode != "" {
					s.keyPolicies = nativePolicy(tc.mode, requestCheck, tc.action)
				}
				g := newNativeGateway(t, s)
				shape := api.text
				if tc.image {
					shape = api.image
				}
				body := fmt.Sprintf(shape, stream, tc.text, "")
				code, answer := g.do(t, path, body)
				if code != tc.code || strings.Contains(answer, "an answer") != (code == 200) {
					t.Fatalf("HTTP %d, want %d: %.300s", code, tc.code, answer)
				}
				var want []string
				switch {
				case tc.redacted: // a rewrite does not keep the space between the members
					var sent bytes.Buffer
					if err := json.Compact(&sent, []byte(strings.Replace(body, kpRedactEmail, "[REDACTED:email]", 1))); err != nil {
						t.Fatal(err)
					}
					want = []string{sent.String()}
				case code == 200:
					want = []string{body}
				}
				if got := g.bodies(); !slices.Equal(got, want) {
					t.Errorf("the provider got %q, want %q", got, want)
				}
				results, _ := g.entry(t)["guardrail_results"].([]any)
				if tc.outcome == "" {
					if len(results) != 0 {
						t.Errorf("the log has %v, want no result", results)
					}
					return
				}
				if len(results) != 1 {
					t.Fatalf("the log has %v, want one result", results)
				}
				result, _ := results[0].(map[string]any)
				if message, _ := result["message"].(string); result["outcome"] != tc.outcome || !strings.Contains(message, tc.message) {
					t.Errorf("the log has %v, want %s with %q", result, tc.outcome, tc.message)
				}
			})
		})
	}
}

// An organization's check that redacts and a key policy on the same request: each does
// its part once, and the provider gets the redacted text.
func TestKeyPolicy_OnANativeRequestThatAnOrganizationsCheckRedacts(t *testing.T) {
	eachNativeAPI(t, func(t *testing.T, api nativeAPI, path string, stream bool) {
		check := &readsRequests{}
		g := newNativeGateway(t, postBlockSetup{checks: map[string]guardrails.Guardrail{check.Name(): check},
			orgRequestCheck: requestCheck, requestAction: "redact", keyPolicies: nativePolicy("enforce", check.Name(), "block")})
		if code, answer := g.do(t, path, fmt.Sprintf(api.text, stream, "mail "+kpRedactEmail, "")); code != 200 {
			t.Fatalf("HTTP %d: %s", code, answer)
		}
		if !slices.Equal(check.read, []string{api.model + ": mail " + kpRedactEmail}) {
			t.Errorf("the policy read %q", check.read)
		}
		if sent := g.bodies(); len(sent) != 1 || strings.Contains(sent[0], kpRedactEmail) || !strings.Contains(sent[0], "mail [REDACTED:email]") {
			t.Errorf("the provider got %q", sent)
		}
	})
}

// A key gets a policy on the answer while its call is at the provider. That call keeps
// the configuration it began with, so the policy does not run for it. A stream is refused
// at the start under such a policy.
func TestANativeCallKeepsThePoliciesItBeganWith(t *testing.T) {
	for _, api := range nativeAPIs {
		t.Run(api.name, func(t *testing.T) {
			check := &readsRequests{stage: guardrails.StagePost}
			g := newNativeGateway(t, postBlockSetup{checks: map[string]guardrails.Guardrail{check.Name(): check}})
			g.during = func() { g.givePolicy(t, "enforce", check.Name()) }
			if code, answer := g.do(t, api.plain, fmt.Sprintf(api.text, false, "forbidden", "")); code != 200 || len(check.read) != 0 {
				t.Errorf("HTTP %d, the policy read %q: %s", code, check.read, answer)
			}
		})
	}
}

// A key gets a policy on the request while its call is at the provider. The next call is
// checked before it is sent.
func TestAKeyGetsAPolicyWhileItsNativeCallRuns(t *testing.T) {
	eachNativeAPI(t, func(t *testing.T, api nativeAPI, path string, stream bool) {
		check := &readsRequests{}
		g := newNativeGateway(t, postBlockSetup{checks: map[string]guardrails.Guardrail{check.Name(): check}})
		g.during = func() { g.givePolicy(t, "enforce", check.Name()) }
		body := fmt.Sprintf(api.text, stream, "forbidden", "")
		if code, answer := g.do(t, path, body); code != 200 || len(check.read) != 0 {
			t.Fatalf("the call that ran when the policy came: HTTP %d, the policy read %q: %s", code, check.read, answer)
		}
		if code, answer := g.do(t, path, body); code != 403 || !strings.Contains(answer, "content_blocked") || len(check.read) != 1 {
			t.Errorf("the next call: HTTP %d, the policy read %q: %s", code, check.read, answer)
		}
		if n := len(g.bodies()); n != 1 {
			t.Errorf("the provider got %d calls, want the first alone", n)
		}
	})
}

// madeView is a plugin that keeps whether the view of a request was there when the
// request reached it, and whether it was made at all. before runs once, ahead of that.
type madeView struct {
	priority    int
	there, made bool
	dropped     bool // the wait for a first reader had ended when the answer came
	before      func()
	slow        time.Duration // what making the view takes longer
}

func (*madeView) Name() string    { return "made-view" }
func (p *madeView) Priority() int { return p.priority }
func (p *madeView) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if p.before != nil {
		p.before()
		p.before = nil
	}
	p.made = false
	rc.AfterSelectedGuardrailRequest(func() { time.Sleep(p.slow); p.made = true })
	p.there = p.made
	return pipeline.ResultContinue()
}
func (p *madeView) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.dropped = false
	rc.AfterSelectedGuardrailRequest(func() { p.dropped = true })
	return pipeline.ResultContinue()
}

// getsView is a check that keeps whether it got the view of the request.
type getsView struct{ got bool }

func (*getsView) Name() string            { return "gets-view" }
func (*getsView) Stage() guardrails.Stage { return guardrails.StagePre }
func (c *getsView) Check(_ context.Context, in *guardrails.CheckInput) *guardrails.CheckResult {
	c.got = in.InspectionRequest != nil
	return &guardrails.CheckResult{Pass: true}
}

type requestOnlyCheck struct{ getsView }

func (*requestOnlyCheck) ChecksRequestOnly() {}

// The view of a Messages request is made for a policy of its key and for a check that may
// read it, and for nothing else. It is there before the first plugin runs. The provider
// gets the same bytes either way.
func TestTheViewOfAMessagesRequestIsMadeForItsReader(t *testing.T) {
	other := nativePolicy("enforce", requestCheck, "block")
	other[0].KeyIDs = []string{"another key"}
	enabled := func(name string) map[string]*tenant.GuardrailCheck {
		return map[string]*tenant.GuardrailCheck{name: {Enabled: true, Action: "block", ConfidenceThreshold: 0.1}}
	}
	reads, marked := &getsView{}, &requestOnlyCheck{}
	checks := map[string]guardrails.Guardrail{"reads": reads, "marked": marked, "secret-detection": secrets.New(nil)}
	for _, tc := range []struct {
		name  string
		setup postBlockSetup
		made  bool
	}{
		{"no check", postBlockSetup{}, false},
		{"another key's policy", postBlockSetup{keyPolicies: other}, false},
		{"the key's policy", postBlockSetup{keyPolicies: nativePolicy("enforce", requestCheck, "block")}, true},
		{"a marked check", postBlockSetup{checks: checks, orgChecks: enabled("marked")}, false},
		{"a marked rule", postBlockSetup{checks: checks, requestRule: "marked"}, false},
		{"a check without the mark", postBlockSetup{checks: checks, orgChecks: enabled("reads")}, true},
		{"secret-detection", postBlockSetup{checks: checks, orgChecks: enabled("secret-detection")}, true},
		{"a rule without the mark", postBlockSetup{checks: checks, requestRule: "reads"}, true},
		{"a marked rule and a check without the mark", postBlockSetup{checks: checks, requestRule: "marked", orgChecks: enabled("reads")}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bothShapes(t, func(t *testing.T, stream bool) {
				view, api := &madeView{}, nativeAPIs[0]
				tc.setup.plugins = []pipeline.Plugin{view}
				reads.got, marked.got = false, false
				g := newNativeGateway(t, tc.setup)
				body := fmt.Sprintf(api.text, stream, "hi", "")
				if code, answer := g.do(t, api.plain, body); code != 200 || !slices.Equal(g.bodies(), []string{body}) {
					t.Fatalf("HTTP %d, the provider got %q: %s", code, g.bodies(), answer)
				}
				if !view.dropped {
					t.Error("the request waited for a first reader during the call")
				}
				if view.there != tc.made || view.made != tc.made || marked.got || reads.got != strings.Contains(tc.name, "without the mark") {
					t.Errorf("there at the first plugin %v, made %v, want %v; the marked check got it %v, the other one %v", view.there, view.made, tc.made, marked.got, reads.got)
				}
			})
		})
	}
}

// A policy that is published after the handler has looked for a reader, and before the
// request takes its snapshot, decides and is logged as one that was there all the time.
func TestKeyPolicy_PublishedWhileAMessagesRequestReachesTheChecks(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		api := nativeAPIs[0]
		for name, body := range map[string]string{
			"passes": fmt.Sprintf(api.text, stream, "hi", ""), "blocks": fmt.Sprintf(api.text, stream, "forbidden", ""),
			"no complete text": fmt.Sprintf(api.image, stream, "hi", ""),
		} {
			t.Run(name, func(t *testing.T) {
				call := func(late bool) (code int, answer string, results any, read []string, view *madeView) {
					check := &readsRequests{}
					view = &madeView{}
					g := newNativeGateway(t, postBlockSetup{checks: map[string]guardrails.Guardrail{check.Name(): check}, plugins: []pipeline.Plugin{view}})
					give := func() { g.givePolicy(t, "enforce", check.Name()) }
					if view.before = give; !late {
						view.before = nil
						give()
					}
					code, answer = g.do(t, api.plain, body)
					return code, answer, g.entry(t)["guardrail_results"], check.read, view
				}
				code, answer, results, read, _ := call(false)
				lateCode, lateAnswer, lateResults, lateRead, view := call(true)
				if view.there || !view.made {
					t.Fatalf("the view was there at the first plugin %v, made %v: the policy did not come in between", view.there, view.made)
				}
				if (code == 200) != (name == "passes") || lateCode != code || lateAnswer != answer && code != 200 || !slices.Equal(lateRead, read) || fmt.Sprint(lateResults) != fmt.Sprint(results) {
					t.Errorf("late: HTTP %d %s, read %q, log %v\nfrom the start: HTTP %d %s, read %q, log %v", lateCode, lateAnswer, lateRead, lateResults, code, answer, read, results)
				}
			})
		}
	})
}

// A policy reads the model by the name that the provider gets, not the one with the
// provider's own name in front.
func TestKeyPolicy_ReadsTheModelThatAMessagesRequestSends(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		check, api := &readsRequests{}, nativeAPIs[0]
		g := newNativeGateway(t, postBlockSetup{checks: map[string]guardrails.Guardrail{check.Name(): check}, keyPolicies: nativePolicy("enforce", check.Name(), "block")})
		body := strings.Replace(fmt.Sprintf(api.text, stream, "hi", ""), postBlockClaude, "anthropic/"+postBlockClaude, 1)
		if code, answer := g.do(t, api.plain, body); code != 200 || !slices.Equal(check.read, []string{postBlockClaude + ": hi"}) {
			t.Errorf("HTTP %d, the policy read %q: %s", code, check.read, answer)
		}
		if sent := g.bodies(); len(sent) != 1 || strings.Contains(sent[0], "anthropic/") {
			t.Errorf("the provider got %q", sent)
		}
	})
}

// aSecret is a text that secret-detection finds.
const aSecret = "ghp_" + "0123456789abcdefghijABCDEFGHIJ012345"

// secret-detection reads the members beside the messages too, also when a rule of the
// config file has redacted the text before it.
func TestSecretDetection_OnAMemberOfANativeRequest(t *testing.T) {
	members := map[string]string{
		"messages":  `,"stop_sequences":["` + aSecret + `"]`,
		"genai":     `,"generationConfig":{"stopSequences":["` + aSecret + `"]}`,
		"responses": `,"metadata":{"note":"` + aSecret + `"}`,
	}
	for _, tc := range []struct{ redacts, failOpen bool }{{false, false}, {true, false}, {false, true}, {true, true}} {
		t.Run(fmt.Sprintf("after a rule that redacts %v, fail open %v", tc.redacts, tc.failOpen), func(t *testing.T) {
			eachNativeAPI(t, func(t *testing.T, api nativeAPI, path string, stream bool) {
				s := postBlockSetup{failOpen: tc.failOpen, checks: map[string]guardrails.Guardrail{"secret-detection": secrets.New(nil)},
					orgChecks: map[string]*tenant.GuardrailCheck{"secret-detection": {Enabled: true, Action: "block", ConfidenceThreshold: 0.1}}}
				if tc.failOpen { // a check that comes to its limit lets the request pass
					s.checkTimeout = 500 * time.Millisecond
				}
				if tc.redacts {
					s.requestRule, s.requestAction = requestCheck, "redact"
				}
				g := newNativeGateway(t, s)
				text := "mail " + kpRedactEmail
				if code, answer := g.do(t, path, fmt.Sprintf(api.text, stream, text, "")); code != 200 {
					t.Errorf("without a secret: HTTP %d: %s", code, answer)
				}
				if sent := g.bodies(); len(sent) != 1 || strings.Contains(sent[0], "mail [REDACTED:email]") != tc.redacts {
					t.Errorf("the provider got %q", sent)
				}
				code, answer := g.do(t, path, fmt.Sprintf(api.text, stream, text, members[api.name]))
				if code != 403 || strings.Contains(answer, aSecret) || len(g.bodies()) != 1 {
					t.Errorf("with a secret: HTTP %d after %d calls: %s", code, len(g.bodies()), answer)
				}
			})
		})
	}
}

// secret-detection that is published after the handler has looked for a reader, and before
// the request takes its snapshot, reads the request as the caller wrote it: a rule that
// redacts the text before it changes nothing for it. The time that it takes to make the
// view is not part of the check's own limit.
func TestSecretDetection_PublishedWhileAMessagesRequestReachesTheChecks(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		const limit = 500 * time.Millisecond
		api, view := nativeAPIs[0], &madeView{slow: limit + 200*time.Millisecond}
		g := newNativeGateway(t, postBlockSetup{failOpen: true, checkTimeout: limit, checks: map[string]guardrails.Guardrail{"secret-detection": secrets.New(nil)},
			requestRule: requestCheck, requestAction: "redact", plugins: []pipeline.Plugin{view}})
		view.before = func() {
			tenants := g.srv.handlers.tenantStore
			tenants.Set(postBlockOrg, &tenant.OrgConfig{Providers: tenants.Get(postBlockOrg).Providers, Guardrails: &tenant.GuardrailConfig{
				Checks: map[string]*tenant.GuardrailCheck{"secret-detection": {Enabled: true, Action: "block", ConfidenceThreshold: 0.1}}}})
			if err := g.srv.engine.Plugin("guardrails").(*guardrails.GuardrailPlugin).ReloadOrg(postBlockOrg); err != nil {
				t.Error(err)
			}
		}
		code, answer := g.do(t, api.plain, fmt.Sprintf(api.text, stream, "mail "+kpRedactEmail, `,"stop_sequences":["`+aSecret+`"]`))
		if code != 403 || strings.Contains(answer, aSecret) || len(g.bodies()) != 0 {
			t.Errorf("HTTP %d after %d calls: %s", code, len(g.bodies()), answer)
		}
		if view.there || !view.made {
			t.Errorf("the view was there at the first plugin %v, made %v: the check did not come in between", view.there, view.made)
		}
	})
}

// A GenAI request that gives a function's parameters twice is refused before the provider
// is called, also for a key without a policy.
func TestAGenAIRequestWithTwoSchemasForAFunctionIsRefused(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		api, g := nativeAPIs[1], newNativeGateway(t, postBlockSetup{})
		path := api.plain
		if stream {
			path = api.path
		}
		code, answer := g.do(t, path, fmt.Sprintf(api.text, stream, "hi",
			`,"tools":[{"functionDeclarations":[{"name":"look","parameters":{"type":"OBJECT"},"parametersJsonSchema":{"type":"object"}}]}]`))
		if code != 400 || !strings.Contains(answer, "Cannot inspect GenAI request") || len(g.bodies()) != 0 {
			t.Errorf("HTTP %d after %d calls: %s", code, len(g.bodies()), answer)
		}
	})
}
