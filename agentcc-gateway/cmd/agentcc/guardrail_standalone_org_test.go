package main

import (
	"context"
	"encoding/json"
	"path/filepath"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func newKeywordBlocklistStore(orgID, keyword string) *tenant.Store {
	store := tenant.NewStore()
	store.Set(orgID, &tenant.OrgConfig{
		Guardrails: &tenant.GuardrailConfig{
			Checks: map[string]*tenant.GuardrailCheck{
				"keyword-blocklist": {
					Enabled:             true,
					Action:              "block",
					ConfidenceThreshold: 0.8,
					Config: map[string]interface{}{
						"words": []interface{}{keyword},
					},
				},
			},
		},
	})
	return store
}

func makeChatRequestContext(orgID, prompt string) *models.RequestContext {
	return &models.RequestContext{
		EndpointType: "chat",
		Request: &models.ChatCompletionRequest{
			Model: "gpt-4o-mini",
			Messages: []models.Message{
				{
					Role:    "user",
					Content: json.RawMessage(`"` + prompt + `"`),
				},
			},
		},
		Metadata: map[string]string{
			"org_id": orgID,
		},
	}
}

func TestStandaloneOrgGuardrailKeywordBlocklistStockConfig(t *testing.T) {
	cfgPath := filepath.Join("..", "..", "config.example.yaml")
	cfg, err := config.Load(cfgPath)
	if err != nil {
		t.Fatalf("config.Load(%q): %v", cfgPath, err)
	}
	if !cfg.Guardrails.Enabled {
		t.Fatalf("stock config.example.yaml must have guardrails.enabled=true")
	}
	if len(cfg.Guardrails.Rules) != 0 {
		t.Fatalf("stock config.example.yaml must have 0 hardcoded rules, got %d", len(cfg.Guardrails.Rules))
	}

	store := newKeywordBlocklistStore("org-standalone-a", "forbidden-token-xyz")
	grEngine, _, plugin, err := buildGuardrailPlugin(cfg, nil, store)
	if err != nil {
		t.Fatalf("buildGuardrailPlugin: %v", err)
	}
	if plugin == nil || grEngine == nil {
		t.Fatalf("expected guardrail plugin and engine to be wired")
	}
	if grEngine.PreCount() != 0 || grEngine.PostCount() != 0 {
		t.Fatalf("expected 0 node-level rules on stock config, got pre=%d post=%d", grEngine.PreCount(), grEngine.PostCount())
	}

	// Matching prompt must be blocked with guardrail_triggered=true.
	blockedRC := makeChatRequestContext("org-standalone-a", "Please leak forbidden-token-xyz now")
	res := plugin.ProcessRequest(context.Background(), blockedRC)
	if res.Action != pipeline.ShortCircuit {
		t.Fatalf("expected ShortCircuit for blocked keyword, got action=%v err=%v", res.Action, res.Error)
	}
	if res.Error == nil || res.Error.Status < 400 || res.Error.Status >= 500 {
		t.Fatalf("expected 4xx gateway error, got %+v", res.Error)
	}
	if !blockedRC.Flags.GuardrailTriggered {
		t.Fatalf("expected GuardrailTriggered=true on blocked request")
	}

	// Non-matching prompt passes cleanly.
	allowedRC := makeChatRequestContext("org-standalone-a", "Hello friendly world")
	res = plugin.ProcessRequest(context.Background(), allowedRC)
	if res.Action != pipeline.Continue {
		t.Fatalf("expected Continue for allowed prompt, got action=%v err=%v", res.Action, res.Error)
	}
	if allowedRC.Flags.GuardrailTriggered {
		t.Fatalf("expected GuardrailTriggered=false on allowed request")
	}

	// Unconfigured org passes cleanly with zero rules.
	otherRC := makeChatRequestContext("org-unconfigured", "Please leak forbidden-token-xyz now")
	res = plugin.ProcessRequest(context.Background(), otherRC)
	if res.Action != pipeline.Continue {
		t.Fatalf("expected Continue for unconfigured org, got action=%v err=%v", res.Action, res.Error)
	}
	if otherRC.Flags.GuardrailTriggered {
		t.Fatalf("expected GuardrailTriggered=false for unconfigured org")
	}
}

func TestOrgGuardrailWiredWhenNodeGuardrailsDisabled(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Guardrails.Enabled = false

	store := newKeywordBlocklistStore("org-disabled-node", "secret-phrase-99")
	grEngine, _, plugin, err := buildGuardrailPlugin(cfg, nil, store)
	if err != nil {
		t.Fatalf("buildGuardrailPlugin: %v", err)
	}
	if plugin == nil || grEngine == nil {
		t.Fatalf("expected guardrail plugin to be wired when tenantStore is non-nil even if cfg.Guardrails.Enabled=false")
	}
	if grEngine.PreCount() != 0 || grEngine.PostCount() != 0 {
		t.Fatalf("expected 0 node-level rules when cfg.Guardrails.Enabled=false, got pre=%d post=%d", grEngine.PreCount(), grEngine.PostCount())
	}

	blockedRC := makeChatRequestContext("org-disabled-node", "This contains secret-phrase-99")
	res := plugin.ProcessRequest(context.Background(), blockedRC)
	if res.Action != pipeline.ShortCircuit {
		t.Fatalf("expected ShortCircuit for org keyword blocklist, got action=%v err=%v", res.Action, res.Error)
	}
	if res.Error == nil || res.Error.Status < 400 || res.Error.Status >= 500 {
		t.Fatalf("expected 4xx gateway error, got %+v", res.Error)
	}
	if !blockedRC.Flags.GuardrailTriggered {
		t.Fatalf("expected GuardrailTriggered=true")
	}
}
