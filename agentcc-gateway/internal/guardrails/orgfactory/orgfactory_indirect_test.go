package orgfactory_test

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails/indirect"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/orgfactory"
)

// An org check named indirect-prompt-injection is built as the built-in, and
// a custom check an org saved under that name keeps its own implementation.
func TestOrgIndirectBuiltinDoesNotReplaceACustomCheckOfTheSameName(t *testing.T) {
	build := orgfactory.New(nil)

	for name, cfg := range map[string]map[string]interface{}{
		"no config":      nil,
		"builtin config": {"sensitivity": "high", "scan_roles": []interface{}{"tool"}},
		"invalid config": {"scan_roles": []interface{}{"tools"}},
	} {
		g, ok := build("indirect-prompt-injection", cfg).(*indirect.IndirectInjectionGuardrail)
		if !ok {
			t.Fatalf("%s: built-in not created", name)
		}
		if (g.ValidateConfig() != nil) != (name == "invalid config") {
			t.Errorf("%s: ValidateConfig() = %v", name, g.ValidateConfig())
		}
	}

	for name, cfg := range map[string]map[string]interface{}{
		"webhook":         {"url": "https://guard.example/check"},
		"expression":      {"expression": "true"},
		"futureagi":       {"provider": "futureagi"},
		"external":        {"provider": "lakera"},
		"tool permission": {"provider": "tool_permission"},
		"mcp security":    {"provider": "mcp_security"},
	} {
		if _, ok := build("indirect-prompt-injection", cfg).(*indirect.IndirectInjectionGuardrail); ok {
			t.Errorf("%s config was replaced by the built-in", name)
		}
	}
}
