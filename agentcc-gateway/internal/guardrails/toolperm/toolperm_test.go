package toolperm

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestToolPermGuardrail_Allowlist_Passes(t *testing.T) {
	g := New("test-perm", map[string]interface{}{
		"mode":     "allowlist",
		"tools":    "file_read,file_write,search",
		"apply_to": "request",
		"provider": "tool_permission",
	})

	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Tools: []models.Tool{
				{Function: models.ToolFunction{Name: "file_read"}},
				{Function: models.ToolFunction{Name: "search"}},
			},
		},
	}

	result := g.Check(context.Background(), input)
	if !result.Pass {
		t.Errorf("expected pass, got fail: %s", result.Message)
	}
}

func TestToolPermGuardrail_Allowlist_Blocks(t *testing.T) {
	g := New("test-perm", map[string]interface{}{
		"mode":     "allowlist",
		"tools":    "file_read,search",
		"apply_to": "request",
		"provider": "tool_permission",
	})

	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Tools: []models.Tool{
				{Function: models.ToolFunction{Name: "file_read"}},
				{Function: models.ToolFunction{Name: "db_delete"}},
			},
		},
	}

	result := g.Check(context.Background(), input)
	if result.Pass {
		t.Error("expected fail for unlisted tool, got pass")
	}
	if result.Score != 1.0 {
		t.Errorf("expected score 1.0, got %f", result.Score)
	}
}

func TestToolPermGuardrail_Denylist_Blocks(t *testing.T) {
	g := New("test-perm", map[string]interface{}{
		"mode":     "denylist",
		"tools":    "db_delete,rm_file",
		"apply_to": "request",
		"provider": "tool_permission",
	})

	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Tools: []models.Tool{
				{Function: models.ToolFunction{Name: "db_delete"}},
			},
		},
	}

	result := g.Check(context.Background(), input)
	if result.Pass {
		t.Error("expected fail for denied tool, got pass")
	}
}

func TestToolPermGuardrail_Denylist_Passes(t *testing.T) {
	g := New("test-perm", map[string]interface{}{
		"mode":     "denylist",
		"tools":    "db_delete,rm_file",
		"apply_to": "request",
		"provider": "tool_permission",
	})

	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Tools: []models.Tool{
				{Function: models.ToolFunction{Name: "file_read"}},
				{Function: models.ToolFunction{Name: "search"}},
			},
		},
	}

	result := g.Check(context.Background(), input)
	if !result.Pass {
		t.Errorf("expected pass, got fail: %s", result.Message)
	}
}

func TestToolPermGuardrail_Wildcard(t *testing.T) {
	g := New("test-perm", map[string]interface{}{
		"mode":     "denylist",
		"tools":    "file_*,db_*",
		"apply_to": "request",
		"provider": "tool_permission",
	})

	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Tools: []models.Tool{
				{Function: models.ToolFunction{Name: "file_write"}},
			},
		},
	}

	result := g.Check(context.Background(), input)
	if result.Pass {
		t.Error("expected fail for wildcard-matched tool, got pass")
	}
}

func TestToolPermGuardrail_AuditMode(t *testing.T) {
	g := New("test-perm", map[string]interface{}{
		"mode":     "audit",
		"tools":    "db_*",
		"apply_to": "request",
		"provider": "tool_permission",
	})

	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Tools: []models.Tool{
				{Function: models.ToolFunction{Name: "db_delete"}},
			},
		},
	}

	result := g.Check(context.Background(), input)
	if !result.Pass {
		t.Error("audit mode should always pass")
	}
	if result.Details == nil {
		t.Error("audit mode should populate details")
	}
}

func TestToolPermGuardrail_EmptyTools(t *testing.T) {
	g := New("test-perm", map[string]interface{}{
		"mode":     "denylist",
		"tools":    "db_delete",
		"apply_to": "request",
		"provider": "tool_permission",
	})

	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{},
	}

	result := g.Check(context.Background(), input)
	if !result.Pass {
		t.Error("empty tools should pass")
	}
}

func TestToolPermGuardrail_ResponseToolCalls(t *testing.T) {
	g := New("test-perm", map[string]interface{}{
		"mode":     "denylist",
		"tools":    "dangerous_tool",
		"apply_to": "both",
		"provider": "tool_permission",
	})

	tcContent, _ := json.Marshal("hello")
	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{Model: "test"},
		Response: &models.ChatCompletionResponse{
			Choices: []models.Choice{
				{
					Message: models.Message{
						Role:    "assistant",
						Content: tcContent,
						ToolCalls: []models.ToolCall{
							{ID: "tc1", Type: "function", Function: models.FunctionCall{Name: "dangerous_tool", Arguments: "{}"}},
						},
					},
				},
			},
		},
	}

	result := g.Check(context.Background(), input)
	if result.Pass {
		t.Error("expected fail for denied tool in response, got pass")
	}
}

func TestToolPermGuardrail_NilInput(t *testing.T) {
	g := New("test-perm", map[string]interface{}{
		"mode":     "denylist",
		"tools":    "x",
		"apply_to": "both",
		"provider": "tool_permission",
	})

	result := g.Check(context.Background(), nil)
	if !result.Pass {
		t.Error("nil input should pass")
	}
}

func TestIsToolPermConfig(t *testing.T) {
	if !IsToolPermConfig(map[string]interface{}{"provider": "tool_permission"}) {
		t.Error("should detect tool_permission provider")
	}
	if IsToolPermConfig(map[string]interface{}{"provider": "lakera"}) {
		t.Error("should not detect lakera as tool_permission")
	}
	if IsToolPermConfig(nil) {
		t.Error("nil should return false")
	}
}

// An org check shaped as the backend pushes it (provider in config, see
// _RULE_PROVIDER_DEFAULTS in futureagi/agentcc/services/config_push.py) is
// built through the plugin's dynamic factory and enforced. The factory mirrors
// the tool-permissions branch of the managed-mode factory in
// cmd/agentcc/main.go. A provider this package does not recognise builds
// nothing, and the plugin then skips the check without an error.
func TestPushedToolPermissionsCheckRunsThroughOrgPlugin(t *testing.T) {
	tests := []struct {
		name        string
		provider    string
		tool        string
		wantBlocked bool
	}{
		{"denied tool is blocked", "tool_permission", "file_delete", true},
		{"other tool passes", "tool_permission", "get_weather", false},
		{"unrecognised provider is skipped", "tool_permissions", "file_delete", false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			store := tenant.NewStore()
			store.Set("org-tool-permissions", &tenant.OrgConfig{
				Guardrails: &tenant.GuardrailConfig{
					Checks: map[string]*tenant.GuardrailCheck{
						"tool-permissions": {
							Enabled:             true,
							Action:              "block",
							ConfidenceThreshold: 0.8,
							Config: map[string]interface{}{
								"provider": tt.provider,
								"mode":     "denylist",
								"tools":    "file_*",
								"apply_to": "request",
							},
						},
					},
				},
			})
			factory := func(name string, cfg map[string]interface{}) guardrails.Guardrail {
				if IsToolPermConfig(cfg) {
					return New(name, cfg)
				}
				return nil
			}
			plugin := guardrails.NewPlugin(nil, nil, factory, nil, store)

			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Request = &models.ChatCompletionRequest{
				Model: "gpt-4o",
				Tools: []models.Tool{{Type: "function", Function: models.ToolFunction{Name: tt.tool}}},
			}
			rc.Model = "gpt-4o"
			rc.Metadata["org_id"] = "org-tool-permissions"

			result := plugin.ProcessRequest(context.Background(), rc)

			if blocked := result.Action == pipeline.ShortCircuit; blocked != tt.wantBlocked {
				t.Fatalf("blocked = %v, want %v", blocked, tt.wantBlocked)
			}
			if tt.wantBlocked && rc.Metadata["guardrail_action"] != "blocked" {
				t.Errorf("guardrail_action = %q, want blocked", rc.Metadata["guardrail_action"])
			}
		})
	}
}
