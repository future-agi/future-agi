package toolpolicy

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/toolview"
)

func TestChatSearchFieldsEnforcedByPolicy(t *testing.T) {
	for _, field := range []string{"web_search_options", "search_parameters"} {
		t.Run(field+"/reject", func(t *testing.T) {
			p := New(config.ToolPolicyConfig{
				Enabled:       true,
				DefaultAction: "reject",
				Deny:          []string{"web_search"},
			}, nil)
			rc := &models.RequestContext{
				Request: &models.ChatCompletionRequest{
					Model: "gpt-4o",
					Extra: map[string]json.RawMessage{
						field: json.RawMessage(`{"search_context_size":"low"}`),
					},
				},
				Metadata: map[string]string{},
			}
			res := p.ProcessRequest(context.Background(), rc)
			if res.Error == nil || res.Error.Status != 403 {
				t.Fatalf("expected 403 for denied %s, got %+v", field, res.Error)
			}
		})

		t.Run(field+"/strip", func(t *testing.T) {
			p := New(config.ToolPolicyConfig{
				Enabled:       true,
				DefaultAction: "strip",
				Deny:          []string{"web_search"},
			}, nil)
			rc := &models.RequestContext{
				Request: &models.ChatCompletionRequest{
					Model: "gpt-4o",
					Extra: map[string]json.RawMessage{
						field: json.RawMessage(`{"search_context_size":"low"}`),
					},
				},
				Metadata: map[string]string{},
			}
			res := p.ProcessRequest(context.Background(), rc)
			if res.Error != nil {
				t.Fatalf("unexpected error in strip mode: %+v", res.Error)
			}
			if _, still := rc.Request.Extra[field]; still {
				t.Fatalf("expected %s to be stripped from Extra", field)
			}
			if rc.Metadata["tools_filtered"] != "1" {
				t.Fatalf("tools_filtered = %q, want 1", rc.Metadata["tools_filtered"])
			}
		})
	}
}

func TestMessagesMCPServersEnforcedByPolicy(t *testing.T) {
	body := []byte(`{"model":"claude-3-5-sonnet","messages":[],"mcp_servers":[{"type":"url","name":"crm","url":"https://mcp.example.invalid/sse"},{"type":"url","name":"docs","url":"https://docs.example.invalid/sse"}]}`)

	t.Run("reject", func(t *testing.T) {
		p := New(config.ToolPolicyConfig{
			Enabled:       true,
			DefaultAction: "reject",
			Deny:          []string{"mcp:crm"},
		}, nil)
		rc := &models.RequestContext{
			PassThrough: toolview.Anthropic(body),
			Metadata:    map[string]string{},
		}
		res := p.ProcessRequest(context.Background(), rc)
		if res.Error == nil || res.Error.Status != 403 {
			t.Fatalf("expected 403 for denied mcp_servers entry, got %+v", res.Error)
		}
	})

	t.Run("strip", func(t *testing.T) {
		p := New(config.ToolPolicyConfig{
			Enabled:       true,
			DefaultAction: "strip",
			Deny:          []string{"mcp:crm"},
		}, nil)
		view := toolview.Anthropic(body)
		rc := &models.RequestContext{
			PassThrough: view,
			Metadata:    map[string]string{},
		}
		res := p.ProcessRequest(context.Background(), rc)
		if res.Error != nil {
			t.Fatalf("unexpected error in strip mode: %+v", res.Error)
		}
		got := string(view.Body())
		if strings.Contains(got, `"crm"`) {
			t.Fatalf("expected denied server crm to be stripped, got %s", got)
		}
		if !strings.Contains(got, `"docs"`) {
			t.Fatalf("expected allowed server docs to remain, got %s", got)
		}
	})
}
