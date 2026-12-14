package config

// The W1 gate checks (scripts/scenarios/gates/W1_*.sh) start the real
// gateway from the fixtures/scenario_set_1/gateway*.yaml files, rendered by scn_up
// (scripts/scenarios/lib.sh). The gateway loads them with config.Load, whose
// Validate runs the alias-target-guard alias guard, so a fixture the guard refuses
// leaves every gate check that uses it without a gateway. No other Go test
// loads these files; these render each fixture the way scn_up does and load
// it through config.Load.

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"gopkg.in/yaml.v3"
)

// w1FixtureValues are the scn_up placeholders, filled with fake local values.
var w1FixtureValues = map[string]string{
	"GATEWAY_PORT": "18910",
	"GATEWAY_URL":  "http://127.0.0.1:18910",
	"MOCK_URL":     "http://127.0.0.1:18911",
	"ADMIN_TOKEN":  "scn-admin-w1-fixture-test-0000000000000000",
	"SCN_DIR":      "/nonexistent/scn",
	"SCN_ROOT":     "/nonexistent/scn-root",
	"LANE":         "w1-fixture-test",
}

// renderW1Fixture fills the placeholders and appends the redis block, as
// scn_up's _scn_render_config does when SCN_REDIS is set (the W1 gate
// checks refuse to run without it).
func renderW1Fixture(t *testing.T, name string) string {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "scripts", "scenarios", "gates", "fixtures", "scenario_set_1", name))
	if err != nil {
		t.Fatalf("read fixture %s: %v", name, err)
	}
	text := string(raw)
	for k, v := range w1FixtureValues {
		text = strings.ReplaceAll(text, "@@"+k+"@@", v)
	}
	if strings.Contains(text, "@@") {
		t.Fatalf("fixture %s has a placeholder scn_up does not fill", name)
	}
	text = strings.TrimRight(text, "\n") + "\n" +
		"redis:\n  enabled: true\n  address: \"127.0.0.1:16379\"\n  db: 1\n  prefix: \"scn:w1-fixture-test:\"\n"
	path := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// clearAgentccEnv unsets every AGENTCC_* variable for the test, as scn_up
// does before it starts the gateway: only the rendered config configures it.
func clearAgentccEnv(t *testing.T) {
	t.Helper()
	for _, kv := range os.Environ() {
		name, _, _ := strings.Cut(kv, "=")
		if strings.HasPrefix(name, "AGENTCC_") {
			t.Setenv(name, "") // restores the value after the test
			os.Unsetenv(name)
		}
	}
}

// gateway.yaml serves W1_cache_tokens_priced, W1_catalog_pricing,
// W1_priced_capabilities and W1_strip_all, none of which uses an alias.
func TestW1GateFixturesLoadWithAliasGuard(t *testing.T) {
	for _, name := range []string{"gateway.yaml"} {
		t.Run(name, func(t *testing.T) {
			clearAgentccEnv(t)
			cfg, err := Load(renderW1Fixture(t, name))
			if err != nil {
				t.Fatalf("the gateway cannot start from fixtures/scenario_set_1/%s: %v", name, err)
			}
			if err := cfg.validateAliasTargets(); err != nil {
				t.Fatalf("fixtures/scenario_set_1/%s: alias guard: %v", name, err)
			}
		})
	}
}

// withoutRoutingTarget rewrites the rendered config at path without
// routing.targets[model] and returns the new file's path.
func withoutRoutingTarget(t *testing.T, path, model string) string {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var doc map[string]any
	if err := yaml.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("parse rendered config: %v", err)
	}
	routing, _ := doc["routing"].(map[string]any)
	targets, _ := routing["targets"].(map[string]any)
	if _, ok := targets[model]; !ok {
		t.Fatalf("rendered config has no routing.targets[%q]", model)
	}
	delete(targets, model)
	out, err := yaml.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	stripped := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(stripped, out, 0o600); err != nil {
		t.Fatal(err)
	}
	return stripped
}

// strategy_inputs.sh needs aliases whose targets send different models:
// cost-optimized ranks w1/cheapest's three catalog-priced models, and
// adaptive tells w1/adaptive's two models apart by per-model health. The
// alias-target-guard guard refuses exactly that shape until gateway failover judges
// the target it picks, and the alias shapes it accepts (one target, or every
// target the same model_override) send one model, which would let both parts
// pass without testing the strategy, so these fixtures keep their aliases and are refused (a KNOWN
// LIMIT of the gate check). This pins that the alias is the only refusal:
// each fixture loads once its alias is removed, so it starts the gateway as
// soon as the guard admits the alias.
func TestW1StrategyFixturesRefusedOnlyByAliasGuard(t *testing.T) {
	for _, tc := range []struct{ name, alias string }{
		{"gateway-cheapest.yaml", "w1/cheapest"},
		{"gateway-adaptive.yaml", "w1/adaptive"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			clearAgentccEnv(t)
			path := renderW1Fixture(t, tc.name)
			_, err := Load(path)
			if err == nil {
				t.Fatalf("fixtures/scenario_set_1/%s loads: the alias guard admits %s now, so strategy_inputs.sh can run; "+
					"replace this test with a load check", tc.name, tc.alias)
			}
			want := `routing.targets["` + tc.alias + `"]: alias-target-guard: aliased model`
			if !strings.Contains(err.Error(), want) || !strings.Contains(err.Error(), "send different models") {
				t.Fatalf("fixtures/scenario_set_1/%s: want only the alias-target-guard refusal of %s, got: %v", tc.name, tc.alias, err)
			}
			if _, err := Load(withoutRoutingTarget(t, path, tc.alias)); err != nil {
				t.Fatalf("fixtures/scenario_set_1/%s without %s still does not load: %v", tc.name, tc.alias, err)
			}
		})
	}
}
