package otel

import (
	"context"
	"encoding/json"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// flaggingGuardrail fails every check, so its rule's action decides the outcome.
type flaggingGuardrail struct {
	name  string
	stage guardrails.Stage
}

func (g flaggingGuardrail) Name() string            { return g.name }
func (g flaggingGuardrail) Stage() guardrails.Stage { return g.stage }
func (flaggingGuardrail) Check(context.Context, *guardrails.CheckInput) *guardrails.CheckResult {
	return &guardrails.CheckResult{Pass: false, Score: 1, Message: "flagged"}
}

// exactHitCache answers every request as an exact cache hit at the cache's
// priority (35), after the otel plugin (34) has started the span.
type exactHitCache struct{}

func (exactHitCache) Name() string  { return "cache" }
func (exactHitCache) Priority() int { return 35 }
func (exactHitCache) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	out := json.RawMessage(`"cached answer"`)
	resp := &models.ChatCompletionResponse{
		Model:   "gpt-4",
		Choices: []models.Choice{{Index: 0, Message: models.Message{Role: "assistant", Content: out}}},
		Usage:   &models.Usage{PromptTokens: 3, CompletionTokens: 2},
	}
	rc.Response = resp
	rc.Flags.CacheHit = true
	rc.Metadata["cache_status"] = "hit_exact"
	return pipeline.ResultShortCircuit(resp)
}
func (exactHitCache) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// refusingValidator refuses every request at the validation priority (70),
// after pre-stage guardrails (50) have run.
type refusingValidator struct{}

func (refusingValidator) Name() string  { return "validation" }
func (refusingValidator) Priority() int { return 70 }
func (refusingValidator) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultError(models.ErrBadRequest("invalid_request", "request declined by validation"))
}
func (refusingValidator) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func guardrailPlugin(stage, action string) *guardrails.GuardrailPlugin {
	st := guardrails.StagePre
	if stage == "post" {
		st = guardrails.StagePost
	}
	name := stage + "-" + action
	eng := guardrails.NewEngine(config.GuardrailsConfig{
		Rules: []config.GuardrailRuleConfig{{Name: name, Stage: stage, Action: action}},
	}, map[string]guardrails.Guardrail{name: flaggingGuardrail{name: name, stage: st}})
	return guardrails.NewPlugin(eng, nil, nil, nil, nil)
}

// runEngine runs the otel plugin with the given plugins through a real
// pipeline engine and returns the single exported span's attributes.
func runEngine(t *testing.T, extra ...pipeline.Plugin) (map[string]interface{}, *models.RequestContext, error) {
	t.Helper()
	exp := &captureExporter{}
	p := New(config.OTelConfig{
		Enabled:        true,
		Exporter:       "stdout",
		SampleRate:     1.0,
		IncludeBodies:  true,
		CaptureHeaders: []string{"x-custom-*"},
	})
	p.exporter = exp
	e := pipeline.NewEngine(append([]pipeline.Plugin{p}, extra...)...)

	rc := rcWithBodies()
	rc.Response = nil
	rc.Metadata["tenant_note"] = "caller-dimension"
	rc.CustomMetadataKeys = []string{"tenant_note"}
	rc.RequestHeaders = http.Header{"X-Custom-Note": []string{"header-value"}}

	var err error
	if apiErr := e.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		t.Fatal("provider called")
		return nil
	}); apiErr != nil {
		err = apiErr
	}
	spans := exp.Spans()
	if len(spans) != 1 {
		t.Fatalf("exported %d spans, want 1", len(spans))
	}
	return spans[0].Attributes, rc, err
}

func assertCallerAttributes(t *testing.T, attrs map[string]interface{}, wantKept bool) {
	t.Helper()
	for _, key := range []string{"agentcc.metadata.tenant_note", "http.request.header.x-custom-note", "input.value"} {
		_, present := attrs[key]
		if present != wantKept {
			t.Errorf("%s present=%v, want %v", key, present, wantKept)
		}
	}
}

// A warn rule on the output flags a cache hit but refuses nothing, so the hit's
// span keeps its caller metadata, captured headers and bodies.
func TestEngine_CacheHitWithPostWarnGuardrailKeepsCallerAttributes(t *testing.T) {
	attrs, rc, err := runEngine(t, exactHitCache{}, guardrailPlugin("post", "warn"))
	if err != nil {
		t.Fatalf("Process error = %v", err)
	}
	if !rc.Flags.CacheHit || !rc.Flags.ShortCircuited || !rc.Flags.GuardrailTriggered || rc.Flags.GuardrailRefused {
		t.Fatalf("flags = %+v, want a flagged, unrefused cache hit", rc.Flags)
	}
	if rc.Metadata["guardrail_action"] != "warned" {
		t.Fatalf("guardrail_action = %q, want warned", rc.Metadata["guardrail_action"])
	}
	assertCallerAttributes(t, attrs, true)
	if _, ok := attrs["output.value"]; !ok {
		t.Error("output.value missing from a successful cache hit")
	}
}

// A block rule on the output refuses the cache hit, so its span is scrubbed.
func TestEngine_CacheHitWithPostBlockGuardrailScrubsCallerAttributes(t *testing.T) {
	attrs, rc, err := runEngine(t, exactHitCache{}, guardrailPlugin("post", "block"))
	if err == nil {
		t.Fatal("Process returned no error for a blocked cache hit")
	}
	if !rc.Flags.GuardrailRefused {
		t.Fatalf("flags = %+v, want GuardrailRefused", rc.Flags)
	}
	assertCallerAttributes(t, attrs, false)
}

// A pre-stage warn followed by a refusal from another plugin is not a
// guardrail refusal, so the span keeps its caller attributes.
func TestEngine_PreWarnThenValidationRefusalKeepsCallerAttributes(t *testing.T) {
	attrs, rc, err := runEngine(t, guardrailPlugin("pre", "warn"), refusingValidator{})
	if err == nil {
		t.Fatal("Process returned no error for a refused request")
	}
	if !rc.Flags.ShortCircuited || !rc.Flags.GuardrailTriggered || rc.Flags.GuardrailRefused {
		t.Fatalf("flags = %+v, want a flagged request refused by validation", rc.Flags)
	}
	for _, key := range []string{"agentcc.metadata.tenant_note", "http.request.header.x-custom-note", "input.value"} {
		if _, ok := attrs[key]; !ok {
			t.Errorf("%s missing from a span refused by validation", key)
		}
	}
}

// A pre-stage block refuses the request, so its span is scrubbed.
func TestEngine_PreBlockGuardrailScrubsCallerAttributes(t *testing.T) {
	attrs, rc, err := runEngine(t, guardrailPlugin("pre", "block"))
	if err == nil {
		t.Fatal("Process returned no error for a blocked request")
	}
	if !rc.Flags.GuardrailRefused || !rc.Flags.ShortCircuited {
		t.Fatalf("flags = %+v, want a short-circuited guardrail refusal", rc.Flags)
	}
	assertCallerAttributes(t, attrs, false)
}
