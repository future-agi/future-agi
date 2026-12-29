package guardrails

import (
	"context"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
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

func orgPreStagePlugin(action string) *GuardrailPlugin {
	registry := map[string]Guardrail{
		"rule": &mockGuardrail{name: "rule", stage: StagePre, result: &CheckResult{Pass: true}},
	}
	store := tenant.NewStore()
	store.Set("org-1", &tenant.OrgConfig{
		Guardrails: &tenant.GuardrailConfig{
			Checks: map[string]*tenant.GuardrailCheck{
				"rule": {
					Enabled:             true,
					Action:              action,
					ConfidenceThreshold: 0.8,
				},
			},
		},
	})
	return NewPlugin(nil, registry, nil, nil, store)
}

var uninspectableRouteCases = []struct {
	endpoint string
	reason   string
}{
	{endpoint: "anthropic_messages", reason: "Messages input contains content without a complete text projection"},
	{endpoint: "embedding", reason: "embedding input is not text; token IDs and unsupported input forms cannot be inspected"},
	{endpoint: "completion", reason: "completion prompt is not inspectable text"},
	{endpoint: "genai_generate", reason: "GenAI input contains content without a complete text projection"},
	{endpoint: "responses", reason: "Responses input contains content without a complete text projection"},
	{endpoint: "ocr", reason: "OCR document input cannot be inspected as text"},
	{endpoint: "transcription", reason: "audio input without prompt cannot be inspected as text"},
}

func TestProcessRequestRefusesUninspectableInputAcrossRoutesOnStaticBlock(t *testing.T) {
	for _, tc := range uninspectableRouteCases {
		t.Run(tc.endpoint, func(t *testing.T) {
			p := blocksPreStagePlugin("sync", "block", nil)
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.EndpointType = tc.endpoint
			rc.GuardrailInputUnsupported = tc.reason
			rc.Request = nil
			rc.GuardrailRequest = nil
			rc.PassThrough = nil

			calls := 0
			err := pipeline.NewEngine(p).Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
				calls++
				return nil
			})
			apiErr, ok := err.(*models.APIError)
			if !ok || apiErr.Code != "input_guardrail_unsupported" || apiErr.Status != 403 {
				t.Fatalf("endpoint %s: error = %v, want 403 input_guardrail_unsupported", tc.endpoint, err)
			}
			if apiErr.Message != "input_guardrail_unsupported: "+tc.reason {
				t.Fatalf("endpoint %s: message = %q, want fixed reason message", tc.endpoint, apiErr.Message)
			}
			if calls != 0 {
				t.Fatalf("endpoint %s: provider step ran %d times after refusal", tc.endpoint, calls)
			}
			if !rc.Flags.GuardrailTriggered || !rc.Flags.GuardrailRefused {
				t.Fatalf("endpoint %s: expected GuardrailTriggered and GuardrailRefused to be true", tc.endpoint)
			}
		})
	}
}

func TestProcessRequestRefusesUninspectableInputAcrossRoutesOnOrgBlock(t *testing.T) {
	for _, tc := range uninspectableRouteCases {
		t.Run(tc.endpoint, func(t *testing.T) {
			p := orgPreStagePlugin("block")
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.EndpointType = tc.endpoint
			rc.Metadata["org_id"] = "org-1"
			rc.GuardrailInputUnsupported = tc.reason
			rc.Request = nil
			rc.GuardrailRequest = nil
			rc.PassThrough = nil

			calls := 0
			err := pipeline.NewEngine(p).Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
				calls++
				return nil
			})
			apiErr, ok := err.(*models.APIError)
			if !ok || apiErr.Code != "input_guardrail_unsupported" || apiErr.Status != 403 {
				t.Fatalf("endpoint %s: error = %v, want 403 input_guardrail_unsupported", tc.endpoint, err)
			}
			if calls != 0 {
				t.Fatalf("endpoint %s: provider step ran %d times after refusal", tc.endpoint, calls)
			}
			if !rc.Flags.GuardrailTriggered || !rc.Flags.GuardrailRefused {
				t.Fatalf("endpoint %s: expected GuardrailTriggered and GuardrailRefused to be true", tc.endpoint)
			}
		})
	}
}

func TestProcessRequestForwardsUninspectableInputWhenNonBlocking(t *testing.T) {
	nonBlockingSetups := []struct {
		name      string
		plugin    func() *GuardrailPlugin
		reqPolicy string
	}{
		{name: "static warn", plugin: func() *GuardrailPlugin { return blocksPreStagePlugin("sync", "warn", nil) }},
		{name: "static log", plugin: func() *GuardrailPlugin { return blocksPreStagePlugin("sync", "log", nil) }},
		{name: "static async block", plugin: func() *GuardrailPlugin { return blocksPreStagePlugin("async", "block", nil) }},
		{name: "static block with request log-only", plugin: func() *GuardrailPlugin { return blocksPreStagePlugin("sync", "block", nil) }, reqPolicy: "log-only"},
		{name: "org warn", plugin: func() *GuardrailPlugin { return orgPreStagePlugin("warn") }},
		{name: "org log", plugin: func() *GuardrailPlugin { return orgPreStagePlugin("log") }},
	}

	for _, setup := range nonBlockingSetups {
		for _, tc := range uninspectableRouteCases {
			t.Run(setup.name+"/"+tc.endpoint, func(t *testing.T) {
				p := setup.plugin()
				rc := models.AcquireRequestContext()
				defer rc.Release()
				rc.EndpointType = tc.endpoint
				rc.Metadata["org_id"] = "org-1"
				rc.Metadata["auth_key_id"] = "key-1"
				if setup.reqPolicy != "" {
					rc.Metadata["x-guardrail-policy"] = setup.reqPolicy
					rc.Metadata["key_allow_policy_override"] = "true"
				}
				rc.GuardrailInputUnsupported = tc.reason
				rc.Request = nil
				rc.GuardrailRequest = nil
				rc.PassThrough = nil

				calls := 0
				err := pipeline.NewEngine(p).Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
					calls++
					return nil
				})
				if err != nil {
					t.Fatalf("%s/%s: unexpected error %v", setup.name, tc.endpoint, err)
				}
				if calls != 1 {
					t.Fatalf("%s/%s: provider step ran %d times, want 1", setup.name, tc.endpoint, calls)
				}
			})
		}
	}
}
