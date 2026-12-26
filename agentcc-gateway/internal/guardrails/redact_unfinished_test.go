package guardrails

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A check whose action is redact, with no remediation in its config, is a
// check that rewrites the request: when its rewrite is not made, the request
// is refused before the provider is called, whatever fail_open says, for an
// organization's check, a key policy's and a rule in the config file. Block,
// warn and log keep following fail_open.

// redactStub takes the action redact, as pii-detection, secret-detection and
// keyword-blocklist do: it rewrites under that action only.
type redactStub struct {
	mode  string // "", timeout, error, panic, unwritten
	score float64
}

func (*redactStub) Name() string       { return "secret-detection" }
func (*redactStub) Stage() Stage       { return StagePre }
func (*redactStub) MutatesInput() bool { return false }
func (g *redactStub) Check(ctx context.Context, input *CheckInput) *CheckResult {
	if input.Action == ActionRedact {
		input.Request.Messages[0].Content = json.RawMessage(`"[REDACTED]"`)
	}
	switch g.mode {
	case "timeout":
		<-ctx.Done()
	case "error":
		return &CheckResult{Err: errors.New("backend check failed")}
	case "panic":
		panic("synthetic failure")
	}
	return &CheckResult{Score: g.score, Message: "matched", Unwritten: g.mode == "unwritten"}
}

var redactSources = []string{"org sequential", "org parallel", "key sequential", "key parallel", "config rule"}

// redactPlugin runs g as the source says, with action.
func redactPlugin(source, action string, failOpen bool, g Guardrail) *GuardrailPlugin {
	const name = "secret-detection"
	checks := map[string]*tenant.GuardrailCheck{name: {Enabled: true, Action: action, ConfidenceThreshold: 0.5}}
	org := &tenant.GuardrailConfig{FailOpen: &failOpen, TimeoutMs: 30}
	rules := config.GuardrailsConfig{FailOpen: failOpen, DefaultTimeout: 30 * time.Millisecond}
	kind, mode, _ := strings.Cut(source, " ")
	switch kind {
	case "org":
		org.PipelineMode, org.Checks = mode, checks
	case "key":
		org.PipelineMode = mode
		org.KeyPolicies = []*tenant.KeyGuardrailPolicy{{ID: "p", Name: "p", Mode: "enforce", KeyIDs: []string{"key-a"}, Checks: checks}}
	default:
		rules.Rules = []config.GuardrailRuleConfig{{Name: name, Stage: "pre", Mode: "sync", Action: action, Threshold: 0.5}}
	}
	store := tenant.NewStore()
	store.Set("org", &tenant.OrgConfig{Guardrails: org})
	registry := map[string]Guardrail{name: g}
	return NewPlugin(NewEngine(rules, registry), registry, nil, nil, store)
}

func assertRefusedAsSent(t *testing.T, res pipeline.PluginResult, rc *models.RequestContext, codes ...string) {
	t.Helper()
	if res.Action == pipeline.Continue || res.Error == nil {
		t.Fatalf("the request went on: %+v, results %+v", res, rc.GuardrailResults)
	}
	known := false
	for _, code := range codes {
		known = known || res.Error.Code == code
	}
	if !known || !strings.Contains(res.Error.Message, "secret-detection") && !strings.Contains(res.Error.Message, "remediation_unavailable") {
		t.Errorf("refused with %s (%s), want one of %v", res.Error.Code, res.Error.Message, codes)
	}
	if len(rc.GuardrailResults) == 0 || rc.GuardrailResults[len(rc.GuardrailResults)-1].Action != "block" {
		t.Errorf("results %+v, want the refusal recorded as a block", rc.GuardrailResults)
	}
	if rc.Request != nil && string(rc.Request.Messages[0].Content) != `"secret"` {
		t.Errorf("content %s, want it as sent", rc.Request.Messages[0].Content)
	}
}

func TestRedactAction_AnUnfinishedRewriteIsRefused(t *testing.T) {
	for _, source := range redactSources {
		for _, mode := range []string{"timeout", "error", "panic", "unwritten"} {
			for _, failOpen := range []bool{false, true} {
				name := source + "/" + mode + map[bool]string{false: "/fail closed", true: "/fail_open"}[failOpen]
				t.Run(name, func(t *testing.T) {
					rc := keyTestContext("key-a")
					res := redactPlugin(source, "redact", failOpen, &redactStub{mode: mode, score: 1}).ProcessRequest(context.Background(), rc)
					assertRefusedAsSent(t, res, rc, "remediation_unavailable", "guardrail_unavailable")
				})
			}
		}
	}
}

// Warn and log go on, and block follows fail_open.
func TestRedactAction_OtherActionsKeepTheirFailurePolicy(t *testing.T) {
	for _, source := range redactSources {
		for _, action := range []string{"block", "warn", "log"} {
			for _, failOpen := range []bool{false, true} {
				t.Run(source+"/"+action+map[bool]string{false: "/fail closed", true: "/fail_open"}[failOpen], func(t *testing.T) {
					rc := keyTestContext("key-a")
					res := redactPlugin(source, action, failOpen, &redactStub{mode: "error"}).ProcessRequest(context.Background(), rc)
					if want := action != "block" || failOpen; (res.Action == pipeline.Continue) != want {
						t.Fatalf("result %+v, want the request to go on: %v", res, want)
					}
					if string(rc.Request.Messages[0].Content) != `"secret"` {
						t.Errorf("content %s, want it as sent", rc.Request.Messages[0].Content)
					}
				})
			}
		}
	}
}

func TestRedactAction_RewritesAboveItsThresholdOnly(t *testing.T) {
	for _, source := range redactSources {
		for score, want := range map[float64]string{0.9: `"[REDACTED]"`, 0.4: `"secret"`} {
			rc := keyTestContext("key-a")
			res := redactPlugin(source, "redact", false, &redactStub{score: score}).ProcessRequest(context.Background(), rc)
			if res.Action != pipeline.Continue || string(rc.Request.Messages[0].Content) != want {
				t.Errorf("%s, score %v: result %+v, content %s, want %s", source, score, res, rc.Request.Messages[0].Content, want)
			}
			if triggered := len(rc.GuardrailResults) == 1 && rc.GuardrailResults[0].Outcome == "redacted"; triggered != (score > 0.5) {
				t.Errorf("%s, score %v: results %+v", source, score, rc.GuardrailResults)
			}
		}
	}
}

// A request the checks cannot read is refused: a body passed through that is
// not its API's, and a chat's tool call whose arguments are nested too deep.
func TestRedactAction_AnUnreadableRequestIsRefused(t *testing.T) {
	deep := strings.Repeat(`{"a":`, MaxArgumentsDepth+1) + `"secret"` + strings.Repeat("}", MaxArgumentsDepth+1)
	for _, source := range redactSources {
		for _, action := range []string{"redact", "log"} {
			t.Run(source+"/"+action+"/passed through", func(t *testing.T) {
				rc := kpWireContext("secret", &kpWire{reason: "the gateway cannot read this request: not its API's JSON"})
				res := redactPlugin(source, action, true, &redactStub{}).ProcessRequest(context.Background(), rc)
				if action == "log" {
					if res.Action != pipeline.Continue {
						t.Fatalf("a check that only logs refused the request: %+v", res)
					}
					return
				}
				assertRefusedAsSent(t, res, rc, "request_unavailable", "remediation_unavailable")
			})
			t.Run(source+"/"+action+"/deep arguments", func(t *testing.T) {
				rc := keyTestContext("key-a")
				rc.Request.Messages = append(rc.Request.Messages, models.Message{Role: "assistant",
					ToolCalls: []models.ToolCall{{ID: "c", Type: "function", Function: models.FunctionCall{Name: "f", Arguments: deep}}}})
				res := redactPlugin(source, action, true, &redactStub{}).ProcessRequest(context.Background(), rc)
				if action == "log" {
					if res.Action != pipeline.Continue {
						t.Fatalf("a check that only logs refused the request: %+v", res)
					}
					return
				}
				assertRefusedAsSent(t, res, rc, "request_unavailable", "remediation_unavailable")
			})
		}
	}
}

// The request that is sent needs no complete projection to be redacted: a
// chat with tools, tool calls and tool results is redacted under a key
// policy too. A policy whose check reads something other than what is sent
// refuses the request instead.
func TestRedactAction_KeyPolicyRedactsTheRequestThatIsSent(t *testing.T) {
	for _, mode := range []string{"sequential", "parallel"} {
		rc := keyTestContext("key-a")
		rc.Inspection = models.NewInspectionState(models.InspectionContract{Operation: "test.chat", Input: models.InspectionSupported})
		rc.Inspection.BindPrincipal("org", "key-a")
		res := redactPlugin("key "+mode, "redact", false, &redactStub{score: 1}).ProcessRequest(context.Background(), rc)
		if res.Action != pipeline.Continue || string(rc.Request.Messages[0].Content) != `"[REDACTED]"` {
			t.Errorf("%s: result %+v, content %s", mode, res, rc.Request.Messages[0].Content)
		}
		if len(rc.GuardrailResults) != 1 || rc.GuardrailResults[0].Outcome != "redacted" {
			t.Errorf("%s: results %+v", mode, rc.GuardrailResults)
		}
	}

	rc := keyTestContext("key-a")
	rc.SelectedGuardrailRequest, rc.Request = rc.Request, nil
	completeKeyTestContext(rc)
	res := redactPlugin("key sequential", "redact", false, &redactStub{score: 1}).ProcessRequest(context.Background(), rc)
	assertRefusedAsSent(t, res, rc, "remediation_unavailable")
}

// A redacting check that could not be built, or whose config is unusable,
// refuses the request. A check that cannot redact runs as log.
func TestRedactAction_ACheckThatCannotRunRefuses(t *testing.T) {
	for g, want := range map[Guardrail]bool{
		unbuiltOrgCheck{name: "secret-detection"}:                      true,
		unavailableKeyPolicyCheck{name: "pii-detection"}:               true,
		invalidSelectedThreshold{Guardrail: &redactStub{}}:             true,
		unbuiltOrgCheck{name: "prompt-injection"}:                      false,
		realtimeTestCheckPointer("prompt-injection"):                   false,
		invalidSelectedThreshold{Guardrail: &mockGuardrail{name: "x"}}: false,
	} {
		if got := mutatesInput(redacting(g, ActionRedact, 0)); got != want {
			t.Errorf("%T %s redacts: %v, want %v", g, g.Name(), got, want)
		}
		if redacting(g, ActionBlock, 0) != g || redacting(g, ActionLog, 0) != g {
			t.Errorf("%T changes under another action", g)
		}
	}
	failing := func(string, map[string]interface{}) Guardrail { panic("cannot be built") }
	open := true
	store := tenant.NewStore()
	store.Set("org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{FailOpen: &open, Checks: map[string]*tenant.GuardrailCheck{
		"secret-detection": {Enabled: true, Action: "redact", Config: map[string]interface{}{"types": []interface{}{"jwt"}}}}}})
	rc := keyTestContext("key-a")
	assertRefusedAsSent(t, NewPlugin(nil, nil, failing, nil, store).ProcessRequest(context.Background(), rc), rc, "remediation_unavailable")
}

func realtimeTestCheckPointer(name string) Guardrail { return &realtimeTestCheck{name: name} }

// A realtime session forwards the client's frames as they came, so a text
// that a redacting check matches is refused there.
func TestRedactAction_RealtimeRefusesWhatItWouldRewrite(t *testing.T) {
	for _, source := range redactSources {
		for action, refused := range map[string]bool{"redact": true, "log": false} {
			rc := keyTestContext("key-a")
			policy, err := redactPlugin(source, action, true, &redactStub{score: 1}).BindRealtime(rc)
			if err != nil {
				t.Fatalf("%s/%s: %v", source, action, err)
			}
			if got := policy.Blocking(StagePre); got != refused {
				t.Errorf("%s/%s: blocking %v, want %v", source, action, got, refused)
			}
			if err := policy.Check(context.Background(), StagePre, "secret"); (err != nil) != refused {
				t.Errorf("%s/%s: %v, want refused %v", source, action, err, refused)
			}
		}
	}
}

// The search that confirms a rewrite finds what is in the body, whatever its
// length, and nothing else.
func TestSearchedText_FindsWhatTheTextHolds(t *testing.T) {
	const text = "1, Alice, alice@example.com, active\n2, Bob, bob@example.com, active\n{\"to\":\"čaj\"}"
	s := newSearchedText([]byte(text))
	for from := range len(text) {
		for to := from; to <= len(text); to++ {
			if !s.contains(text[from:to]) {
				t.Fatalf("%q is not found", text[from:to])
			}
			if other := text[from:to] + "#"; s.contains(other) {
				t.Fatalf("%q is found", other)
			}
		}
	}
	if newSearchedText(nil).contains("alice@example.com") {
		t.Error("found in an empty text")
	}
}

// The names of the checks that take redact are those the console offers it
// for.
func TestRedactAction_NamesMatchTheContract(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "api_contracts", "gateway", "guardrail-check-actions.json"))
	if err != nil {
		t.Fatal(err)
	}
	var contract struct {
		Redact []string `json:"redact"`
	}
	if err := json.Unmarshal(raw, &contract); err != nil {
		t.Fatal(err)
	}
	if len(contract.Redact) != len(redactChecks) {
		t.Fatalf("contract %v, gateway %v", contract.Redact, redactChecks)
	}
	for _, name := range contract.Redact {
		if !redactChecks[name] {
			t.Errorf("%s takes redact in the console, not in the gateway", name)
		}
	}
}
