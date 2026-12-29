package guardrails

import (
	"context"
	"slices"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// callerKeysCapture records the caller metadata keys of each input it checks.
type callerKeysCapture struct {
	name  string
	stage Stage
	seen  [][]string
}

func (g *callerKeysCapture) Name() string { return g.name }
func (g *callerKeysCapture) Stage() Stage { return g.stage }
func (g *callerKeysCapture) Check(_ context.Context, input *CheckInput) *CheckResult {
	g.seen = append(g.seen, slices.Clone(input.CallerMetadataKeys))
	return &CheckResult{Pass: true}
}

// A chat check's input names the caller's own metadata entries, and so does
// the owned copy an org check runs on.
func TestCheckInput_CarriesCallerMetadataKeys(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata["org_id"] = "org-1"
	rc.Metadata["custom_tag"] = "prod"
	rc.CustomMetadataKeys = append(rc.CustomMetadataKeys, "custom_tag")

	input := checkInput(rc, false)
	if !slices.Equal(input.CallerMetadataKeys, []string{"custom_tag"}) {
		t.Fatalf("CallerMetadataKeys = %v, want [custom_tag]", input.CallerMetadataKeys)
	}
	owned, err := cloneCheckInput(input)
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(owned.CallerMetadataKeys, []string{"custom_tag"}) {
		t.Errorf("owned CallerMetadataKeys = %v, want [custom_tag]", owned.CallerMetadataKeys)
	}
}

// A streaming check's input names the caller's own metadata entries, from the
// checker's own copy of them.
func TestStreamChecker_PassesCallerMetadataKeys(t *testing.T) {
	g := &callerKeysCapture{name: "capture", stage: StagePost}
	engine := NewEngine(config.GuardrailsConfig{
		Enabled:        true,
		DefaultTimeout: 5 * time.Second,
		Rules: []config.GuardrailRuleConfig{
			{Name: "capture", Stage: "post", Mode: "sync", Action: "log"},
		},
	}, map[string]Guardrail{"capture": g})

	cfg := config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 5, FailureAction: "stop"}
	request := &models.ChatCompletionRequest{Model: "gpt-4o"}
	metadata := map[string]string{"custom_tag": "prod"}
	keys := []string{"custom_tag"}
	sc := NewStreamChecker(engine, cfg, nil, policy.RequestPolicyNone, request, metadata)
	sc.WithCallerMetadataKeys(keys)
	keys[0] = "other_tag"

	sc.ProcessChunk(context.Background(), makeChunk("enough text for a check"))

	if len(g.seen) != 1 || !slices.Equal(g.seen[0], []string{"custom_tag"}) {
		t.Errorf("checks saw caller metadata keys %v, want one [custom_tag]", g.seen)
	}
}

// A realtime session keeps its own copy of the caller's metadata keys, and
// each check gets its own copy of that, so no check changes what the next
// one sees.
func TestRealtimeCallerMetadataKeysAreOwned(t *testing.T) {
	plugin := NewPlugin(nil, nil, nil, nil, nil)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata["custom_tag"] = "prod"
	rc.CustomMetadataKeys = append(rc.CustomMetadataKeys, "custom_tag")
	bound, apiErr := plugin.BindRealtime(rc, RealtimeTextBoth)
	if apiErr != nil {
		t.Fatalf("bind: %v", apiErr)
	}
	rc.CustomMetadataKeys[0] = "other_tag"
	if !slices.Equal(bound.callerKeys, []string{"custom_tag"}) {
		t.Fatalf("session caller keys = %v, want [custom_tag]", bound.callerKeys)
	}

	mutate := realtimeTestCheck{"mutate", func(_ context.Context, in *CheckInput) *CheckResult {
		in.CallerMetadataKeys[0] = "changed"
		return &CheckResult{Pass: true}
	}}
	var seen []string
	observe := realtimeTestCheck{"observe", func(_ context.Context, in *CheckInput) *CheckResult {
		seen = slices.Clone(in.CallerMetadataKeys)
		return &CheckResult{Pass: true}
	}}
	bound.rules[StagePre] = []resolvedRule{
		{guardrail: mutate, action: ActionLog, timeout: time.Second},
		{guardrail: observe, action: ActionBlock, timeout: time.Second},
	}
	if err := bound.Check(context.Background(), StagePre, "synthetic text"); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(seen, []string{"custom_tag"}) {
		t.Errorf("second check saw caller keys %v, want [custom_tag]", seen)
	}
}
