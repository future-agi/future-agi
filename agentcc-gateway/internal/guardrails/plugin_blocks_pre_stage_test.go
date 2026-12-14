package guardrails

import (
	"context"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// blocksPreStagePlugin builds a plugin with one static pre rule named "rule"
// and, when override is not nil, a key policy for key "key-1" holding it.
// There is no tenant store, so only the static branch of BlocksPreStage runs.
func blocksPreStagePlugin(mode, action string, override *config.KeyGuardrailOverride) *GuardrailPlugin {
	cfg := config.GuardrailsConfig{
		Enabled:        true,
		FailOpen:       true,
		DefaultTimeout: 5 * time.Second,
		Rules:          []config.GuardrailRuleConfig{{Name: "rule", Stage: "pre", Mode: mode, Action: action, Threshold: 0.5}},
	}
	registry := map[string]Guardrail{"rule": &mockGuardrail{name: "rule", stage: StagePre, result: &CheckResult{Pass: true}}}
	var store *policy.Store
	if override != nil {
		store = policy.NewStore()
		store.Register("key-1", &config.KeyGuardrailPolicyConfig{Overrides: []config.KeyGuardrailOverride{*override}})
	}
	return NewPlugin(NewEngine(cfg, registry), registry, nil, store, nil)
}

func TestBlocksPreStageStaticRules(t *testing.T) {
	cases := []struct {
		name      string
		mode      string
		action    string
		override  *config.KeyGuardrailOverride
		reqPolicy string
		want      bool
	}{
		{name: "block sync", mode: "sync", action: "block", want: true},
		{name: "block async", mode: "async", action: "block", want: false},
		{name: "warn sync", mode: "sync", action: "warn", want: false},
		{name: "log sync", mode: "sync", action: "log", want: false},
		{name: "warn with key override block", mode: "sync", action: "warn", override: &config.KeyGuardrailOverride{Name: "rule", Action: "block"}, want: true},
		{name: "block with key override disabled", mode: "sync", action: "block", override: &config.KeyGuardrailOverride{Name: "rule", Disabled: true}, want: false},
		{name: "block with key override warn", mode: "sync", action: "block", override: &config.KeyGuardrailOverride{Name: "rule", Action: "warn"}, want: false},
		{name: "warn with request strict", mode: "sync", action: "warn", reqPolicy: "strict", want: true},
		{name: "async with request strict", mode: "async", action: "warn", reqPolicy: "strict", want: false},
		{name: "block with request log-only", mode: "sync", action: "block", reqPolicy: "log-only", want: false},
		{name: "block with request disabled", mode: "sync", action: "block", reqPolicy: "disabled", want: false},
		{name: "log with key override block and request log-only", mode: "sync", action: "log", override: &config.KeyGuardrailOverride{Name: "rule", Action: "block"}, reqPolicy: "log-only", want: false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			p := blocksPreStagePlugin(tc.mode, tc.action, tc.override)
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata["auth_key_id"] = "key-1"
			if tc.reqPolicy != "" {
				rc.Metadata["x-guardrail-policy"] = tc.reqPolicy
				rc.Metadata["key_allow_policy_override"] = "true"
			}
			if got := p.BlocksPreStage(rc); got != tc.want {
				t.Fatalf("BlocksPreStage = %v, want %v", got, tc.want)
			}
		})
	}
}

func TestBlocksPreStageNoRulesNoTenantStore(t *testing.T) {
	cfg := config.GuardrailsConfig{Enabled: true, DefaultTimeout: 5 * time.Second}
	p := NewPlugin(NewEngine(cfg, map[string]Guardrail{}), map[string]Guardrail{}, nil, nil, nil)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata["org_id"] = "org"
	rc.Metadata["auth_key_id"] = "key-1"
	if p.BlocksPreStage(rc) {
		t.Fatal("BlocksPreStage = true with no static rules and no tenant store, want false")
	}
}

func TestProcessRequestRefusesUninspectableMessagesOnStaticBlock(t *testing.T) {
	p := blocksPreStagePlugin("sync", "block", nil)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.EndpointType = "anthropic_messages"
	rc.GuardrailInputUnsupported = "Messages input contains content without a complete text projection"
	rc.Request = nil
	rc.GuardrailRequest = nil

	calls := 0
	err := pipeline.NewEngine(p).Process(context.Background(), rc, func(context.Context, *models.RequestContext) error { calls++; return nil })
	apiErr, ok := err.(*models.APIError)
	if !ok || apiErr.Code != "input_guardrail_unsupported" || apiErr.Status != 403 {
		t.Fatalf("error = %v, want 403 input_guardrail_unsupported", err)
	}
	if calls != 0 {
		t.Fatalf("provider step ran %d times after the refusal", calls)
	}
	if !rc.Flags.GuardrailTriggered {
		t.Fatal("GuardrailTriggered not set on the refusal")
	}
}

func TestProcessRequestDoesNotRefuseOtherEndpointTypes(t *testing.T) {
	p := blocksPreStagePlugin("sync", "block", nil)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.EndpointType = "embeddings"
	rc.GuardrailInputUnsupported = "embedding input is not text; token IDs and unsupported input forms cannot be inspected"
	rc.Request = nil
	rc.GuardrailRequest = nil

	res := p.ProcessRequest(context.Background(), rc)
	if res.Error != nil && res.Error.Code == "input_guardrail_unsupported" && res.Error.Message == "input_guardrail_unsupported: "+rc.GuardrailInputUnsupported {
		t.Fatalf("embeddings was refused by the Messages-only branch: %v", res.Error)
	}
}
