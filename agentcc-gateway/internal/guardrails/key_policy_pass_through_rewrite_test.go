package guardrails

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// kpWireRewriter rewrites "secret" in every message, as pii-detection's
// redact remediation rewrites a match.
type kpWireRewriter struct{}

func (kpWireRewriter) Name() string          { return "pii" }
func (kpWireRewriter) Stage() Stage          { return StagePre }
func (kpWireRewriter) MutatesInput() bool    { return true }
func (kpWireRewriter) RewritesRequest() bool { return true }
func (kpWireRewriter) Check(_ context.Context, input *CheckInput) *CheckResult {
	matched := false
	for i := range input.Request.Messages {
		if strings.Contains(string(input.Request.Messages[i].Content), "secret") {
			input.Request.Messages[i].Content = json.RawMessage(`"[REDACTED]"`)
			matched = true
		}
	}
	if !matched {
		return &CheckResult{Pass: true}
	}
	return &CheckResult{Score: 1, Message: "matched"}
}

// kpWire is a body passed through to the provider (models.PassThroughRequest):
// sent is the first message as ApplyChecks wrote it into the body.
type kpWire struct {
	chat     *models.ChatCompletionRequest
	reason   string
	applyErr error
	sent     string
}

func (w *kpWire) ChatRequest(context.Context) (*models.ChatCompletionRequest, string) {
	if w.reason != "" {
		return nil, w.reason
	}
	return w.chat, ""
}

func (w *kpWire) ApplyChecks() error {
	if w.applyErr != nil {
		return w.applyErr
	}
	w.sent = string(w.chat.Messages[0].Content)
	return nil
}

func kpWireContext(text string, wire *kpWire) *models.RequestContext {
	rc := models.AcquireRequestContext()
	rc.Metadata["org_id"] = "org"
	rc.Metadata["auth_key_id"] = "key-a"
	content := json.RawMessage(`"` + text + `"`)
	rc.SetSelectedGuardrailRequest(&models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: content}}})
	wire.chat = &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: content}}}
	wire.sent = string(content)
	rc.PassThrough = wire
	completeKeyTestContext(rc)
	return rc
}

// A key policy's rewrite of a request passed through to the provider
// (/v1/responses, native /v1/messages, ...) is written into the body sent,
// not only into the policy's projection of it.
func TestKeyPolicyRewriteReachesPassThroughBody(t *testing.T) {
	for _, mode := range []string{"enforce", "monitor"} {
		t.Run(mode, func(t *testing.T) {
			p := keyTestPlugin(&tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{keyTestPolicy("redact", mode, "log", true)}}, map[string]Guardrail{"pii": kpWireRewriter{}})
			wire := &kpWire{}
			rc := kpWireContext("my secret", wire)
			defer rc.Release()
			if res := p.ProcessRequest(context.Background(), rc); res.Action != pipeline.Continue {
				t.Fatalf("result %+v", res)
			}
			want, outcome := `"[REDACTED]"`, "redacted"
			if mode == "monitor" {
				want, outcome = `"my secret"`, "would_redact"
			}
			if wire.sent != want {
				t.Fatalf("body sent %s, want %s", wire.sent, want)
			}
			// The policy's projection is never rewritten: it may hold text
			// the body's chat view does not.
			if got := string(rc.SelectedGuardrailRequest().Messages[0].Content); got != `"my secret"` {
				t.Fatalf("projection rewritten: %s", got)
			}
			if len(rc.GuardrailResults) != 1 || rc.GuardrailResults[0].Outcome != outcome || strings.Contains(rc.GuardrailResults[0].Message, "forwarded unchanged") {
				t.Fatalf("attribution %+v", rc.GuardrailResults)
			}
		})
	}
}

// A later Enforce block policy reads the client's text, not the rewrite of
// the body: the projection may hold text the body's chat view does not, so
// the request is refused rather than passed on a rewrite it may lack.
func TestKeyPolicyLaterBlockReadsClientTextOnPassThrough(t *testing.T) {
	block := keyTestPolicy("block", "enforce", "block", false)
	block.Priority = 2
	redact := keyTestPolicy("redact", "enforce", "log", true)
	redact.Priority = 1
	g := &keyTestCheck{name: "secret"}
	p := keyTestPlugin(&tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{redact, block}}, map[string]Guardrail{"pii": kpWireRewriter{}, "secret": g})
	wire := &kpWire{}
	rc := kpWireContext("my secret", wire)
	defer rc.Release()
	res := p.ProcessRequest(context.Background(), rc)
	if res.Action != pipeline.ShortCircuit || res.Error == nil || res.Error.Code != "content_blocked" || g.calls != 1 {
		t.Fatalf("result %+v, block calls %d", res, g.calls)
	}
}

// When the rewrite cannot reach the provider the request is refused, never
// sent as the client wrote it.
func TestKeyPolicyUnwritableRewriteRefuses(t *testing.T) {
	for name, wire := range map[string]*kpWire{
		"unreadable body": {reason: "the gateway cannot read this request: too deep"},
		"unwritable body": {applyErr: errors.New("the rewrite of input[0] cannot be written")},
	} {
		t.Run(name, func(t *testing.T) {
			p := keyTestPlugin(&tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{keyTestPolicy("redact", "enforce", "log", true)}}, map[string]Guardrail{"pii": kpWireRewriter{}})
			rc := kpWireContext("my secret", wire)
			defer rc.Release()
			res := p.ProcessRequest(context.Background(), rc)
			if res.Action != pipeline.ShortCircuit || res.Error == nil || res.Error.Code != "remediation_unavailable" {
				t.Fatalf("result %+v", res)
			}
			if strings.Contains(res.Error.Message, "secret") {
				t.Fatalf("refusal leaked content: %s", res.Error.Message)
			}
			last := rc.GuardrailResults[len(rc.GuardrailResults)-1]
			if last.PolicyID != "redact" || last.Outcome != "blocked" {
				t.Fatalf("attribution %+v", rc.GuardrailResults)
			}
		})
	}
}

// A clean request passes untouched.
func TestKeyPolicyPassThroughCleanRequestUnchanged(t *testing.T) {
	p := keyTestPlugin(&tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{keyTestPolicy("redact", "enforce", "log", true)}}, map[string]Guardrail{"pii": kpWireRewriter{}})
	wire := &kpWire{}
	rc := kpWireContext("hello", wire)
	defer rc.Release()
	if res := p.ProcessRequest(context.Background(), rc); res.Action != pipeline.Continue || wire.sent != `"hello"` || len(rc.GuardrailResults) != 0 {
		t.Fatalf("result %+v sent %s results %+v", res, wire.sent, rc.GuardrailResults)
	}
}

// kpDescriptionWire is a kpWire that takes no rewritten description.
type kpDescriptionWire struct{ kpWire }

func (w *kpDescriptionWire) UnwrittenDescriptions() []int { return []int{0} }

// kpDescriptionRewriter rewrites the first tool's description, and "secret" in
// every message.
type kpDescriptionRewriter struct{ kpWireRewriter }

func (kpDescriptionRewriter) RewritesRequest() bool { return false }
func (g kpDescriptionRewriter) Check(ctx context.Context, input *CheckInput) *CheckResult {
	g.kpWireRewriter.Check(ctx, input)
	if len(input.Request.Tools) > 0 {
		input.Request.Tools[0].Function.Description = "[REDACTED]"
	}
	return &CheckResult{Score: 1, Message: "matched"}
}

// A key policy's rewrite of a description that the body did not take does not
// read as redacted, unless a message was. The tool is recorded once.
func TestKeyPolicyRecordsADescriptionTheBodyDidNotTake(t *testing.T) {
	for text, outcome := range map[string]string{"hi": "logged", "my secret": "redacted"} {
		p := keyTestPlugin(&tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{keyTestPolicy("redact", "enforce", "log", true)}}, map[string]Guardrail{"pii": kpDescriptionRewriter{}})
		wire := &kpDescriptionWire{}
		rc := kpWireContext(text, &wire.kpWire)
		rc.PassThrough = wire
		wire.chat.Tools = []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f", Description: "a secret"}}}
		if res := p.ProcessRequest(context.Background(), rc); res.Action != pipeline.Continue {
			t.Fatalf("%q: result %+v", text, res)
		}
		if len(rc.GuardrailResults) != 2 || rc.GuardrailResults[0].Message != "sent unchanged: tool 1, description" || rc.GuardrailResults[1].Outcome != outcome {
			t.Errorf("%q: recorded %+v, want the tool once and the check as %s", text, rc.GuardrailResults, outcome)
		}
		rc.Release()
	}
}

// kpCacheReader keeps the argumentsCache that each of its runs got.
type kpCacheReader struct {
	kpWireRewriter
	caches *[]*argumentsCache
}

func (g kpCacheReader) Check(ctx context.Context, _ *CheckInput) *CheckResult {
	*g.caches = append(*g.caches, cacheOf(ctx))
	return &CheckResult{Pass: true}
}

// The key's policies share what their checks read in the tool calls' arguments,
// also when no other check applies to the request.
func TestKeyPoliciesShareTheArgumentsTheyRead(t *testing.T) {
	var caches []*argumentsCache
	p := keyTestPlugin(&tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{
		keyTestPolicy("one", "enforce", "log", true), keyTestPolicy("two", "enforce", "log", true)}}, map[string]Guardrail{"pii": kpCacheReader{caches: &caches}})
	rc := kpWireContext("hi", &kpWire{})
	defer rc.Release()
	rc.PassThrough = nil
	rc.SetSelectedGuardrailRequest(nil)
	rc.Request = &models.ChatCompletionRequest{Messages: []models.Message{{Role: "assistant", ToolCalls: []models.ToolCall{{ID: "c", Type: "function", Function: models.FunctionCall{Name: "f", Arguments: `{"a":"b"}`}}}}}}
	completeKeyTestContext(rc)
	if res := p.ProcessRequest(context.Background(), rc); res.Action != pipeline.Continue {
		t.Fatalf("result %+v", res)
	}
	if len(caches) != 2 || caches[0] == nil || caches[0] != caches[1] {
		t.Errorf("caches %v, want one shared by both policies", caches)
	}
}
