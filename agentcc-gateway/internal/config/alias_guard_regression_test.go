package config

// alias-target-guard interim guard (fi-sec's release condition until R1 ships):
// gateway failover runs its own router.Select on the requested model and
// does not admit its first pick, so an aliased model whose targets send
// different models can dispatch a target nobody judged. Until that is fixed,
// config load (startup and /-/reload, both config.Load -> Validate) refuses
// such a config instead of warning:
//   (1) an aliased name (a routing.targets entry whose model_override renames
//       the model) with more than one target whose upstream models differ;
//   (2) a model_map name (config model_map, or a model a provider lists,
//       both of which make the registry resolve it with SelectExactModel and
//       fall back to a same-name direct route) that mixes that same-name
//       route with a renaming routing target.

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func ome1057Config() *Config {
	cfg := DefaultConfig()
	off := false
	cfg.Providers = map[string]ProviderConfig{
		"p1": {APIFormat: "openai", BaseURL: "http://127.0.0.1:1", AutoDiscover: &off},
		"p2": {APIFormat: "openai", BaseURL: "http://127.0.0.1:2", AutoDiscover: &off},
	}
	return cfg
}

func TestOME1057AliasGuardRefuses(t *testing.T) {
	cases := []struct {
		name    string
		mutate  func(*Config)
		model   string
		wantMsg string
	}{
		{
			name: "two_targets_differing_overrides",
			mutate: func(c *Config) {
				c.Routing.Targets = map[string][]RoutingTargetConfig{"old": {
					{Provider: "p1", ModelOverride: "new-a"},
					{Provider: "p2", ModelOverride: "new-b"},
				}}
			},
			model: "old", wantMsg: "different models",
		},
		{
			name: "same_name_and_override_mix",
			mutate: func(c *Config) {
				c.Routing.Targets = map[string][]RoutingTargetConfig{"old": {
					{Provider: "p1"},
					{Provider: "p2", ModelOverride: "new"},
				}}
			},
			model: "old", wantMsg: "different models",
		},
		{
			name: "override_equal_to_name_and_override_mix",
			mutate: func(c *Config) {
				c.Routing.Targets = map[string][]RoutingTargetConfig{"old": {
					{Provider: "p1", ModelOverride: "old"},
					{Provider: "p2", ModelOverride: "new"},
				}}
			},
			model: "old", wantMsg: "different models",
		},
		{
			name: "provider_prefixed_same_name_and_override_mix",
			mutate: func(c *Config) {
				c.Routing.Targets = map[string][]RoutingTargetConfig{"old": {
					{Provider: "p1", ModelOverride: "p1/old"},
					{Provider: "p2", ModelOverride: "new"},
				}}
			},
			model: "old", wantMsg: "different models",
		},
		{
			name: "three_targets_one_differs",
			mutate: func(c *Config) {
				c.Routing.Targets = map[string][]RoutingTargetConfig{"old": {
					{Provider: "p1", ModelOverride: "new"},
					{Provider: "p2", ModelOverride: "new"},
					{Provider: "p2", ModelOverride: "other", Priority: 1},
				}}
			},
			model: "old", wantMsg: "different models",
		},
		{
			name: "model_map_mix_other_provider",
			mutate: func(c *Config) {
				c.ModelMap = map[string]string{"old": "p1"}
				c.Routing.Targets = map[string][]RoutingTargetConfig{"old": {
					{Provider: "p2", ModelOverride: "new"},
				}}
			},
			model: "old", wantMsg: "model_map",
		},
		{
			name: "model_map_mix_same_provider",
			mutate: func(c *Config) {
				c.ModelMap = map[string]string{"old": "p1"}
				c.Routing.Targets = map[string][]RoutingTargetConfig{"old": {
					{Provider: "p1", ModelOverride: "new"},
				}}
			},
			model: "old", wantMsg: "model_map",
		},
		{
			name: "model_map_mix_with_same_override_targets",
			mutate: func(c *Config) {
				c.ModelMap = map[string]string{"old": "p1"}
				c.Routing.Targets = map[string][]RoutingTargetConfig{"old": {
					{Provider: "p1", ModelOverride: "new"},
					{Provider: "p2", ModelOverride: "new"},
				}}
			},
			model: "old", wantMsg: "model_map",
		},
		{
			name: "provider_listed_name_mix",
			mutate: func(c *Config) {
				p := c.Providers["p1"]
				p.Models = []string{"old"}
				c.Providers["p1"] = p
				c.Routing.Targets = map[string][]RoutingTargetConfig{"old": {
					{Provider: "p2", ModelOverride: "new"},
				}}
			},
			model: "old", wantMsg: "lists it",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cfg := ome1057Config()
			tc.mutate(cfg)
			err := cfg.Validate()
			if err == nil {
				t.Fatalf("Validate() = nil; want the alias config refused (alias-target-guard)")
			}
			msg := err.Error()
			for _, want := range []string{"alias-target-guard", `"` + tc.model + `"`, tc.wantMsg} {
				if !strings.Contains(msg, want) {
					t.Fatalf("Validate() = %q; want it to contain %q", msg, want)
				}
			}
		})
	}
}

func TestOME1057AliasGuardAllows(t *testing.T) {
	cases := []struct {
		name   string
		mutate func(*Config)
	}{
		{name: "no_alias", mutate: func(c *Config) {}},
		{
			name: "single_target_with_override",
			mutate: func(c *Config) {
				c.Routing.Targets = map[string][]RoutingTargetConfig{"old": {{Provider: "p1", ModelOverride: "new"}}}
			},
		},
		{
			name: "single_target_with_override_provider_lists_new",
			mutate: func(c *Config) {
				p := c.Providers["p1"]
				p.Models = []string{"new"}
				c.Providers["p1"] = p
				c.Routing.Targets = map[string][]RoutingTargetConfig{"old": {{Provider: "p1", ModelOverride: "new"}}}
			},
		},
		{
			name: "two_targets_same_override",
			mutate: func(c *Config) {
				c.Routing.Targets = map[string][]RoutingTargetConfig{"old": {
					{Provider: "p1", ModelOverride: "new"},
					{Provider: "p2", ModelOverride: "new", Weight: 3},
				}}
			},
		},
		{
			name: "two_targets_no_override_round_robin",
			mutate: func(c *Config) {
				c.Routing.DefaultStrategy = "round-robin"
				c.Routing.Targets = map[string][]RoutingTargetConfig{"gpt-4o": {
					{Provider: "p1"},
					{Provider: "p2"},
				}}
			},
		},
		{
			name: "same_name_overrides_only",
			mutate: func(c *Config) {
				c.Routing.Targets = map[string][]RoutingTargetConfig{"gpt-4o": {
					{Provider: "p1", ModelOverride: "gpt-4o"},
					{Provider: "p2", ModelOverride: "p2/gpt-4o"},
					{Provider: "p2"},
				}}
			},
		},
		{
			name: "model_map_name_with_same_name_targets",
			mutate: func(c *Config) {
				c.ModelMap = map[string]string{"gpt-4o": "p1"}
				c.Routing.Targets = map[string][]RoutingTargetConfig{"gpt-4o": {
					{Provider: "p1"},
					{Provider: "p2", ModelOverride: "gpt-4o"},
				}}
			},
		},
		{
			name: "model_map_of_another_name",
			mutate: func(c *Config) {
				c.ModelMap = map[string]string{"gpt-4o": "p1", "new": "p2"}
				c.Routing.Targets = map[string][]RoutingTargetConfig{"old": {{Provider: "p2", ModelOverride: "new"}}}
			},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cfg := ome1057Config()
			tc.mutate(cfg)
			if err := cfg.Validate(); err != nil {
				t.Fatalf("Validate() = %v; want the config loaded", err)
			}
		})
	}
}

// Startup and /-/reload both read the file through Load, so a refused alias
// config can neither start a gateway nor be hot-reloaded into one.
func TestOME1057AliasGuardLoad(t *testing.T) {
	const base = `providers:
  p1:
    api_format: openai
    base_url: http://127.0.0.1:1
    auto_discover: false
  p2:
    api_format: openai
    base_url: http://127.0.0.1:2
    auto_discover: false
`
	write := func(t *testing.T, body string) string {
		t.Helper()
		path := filepath.Join(t.TempDir(), "config.yaml")
		if err := os.WriteFile(path, []byte(base+body), 0o600); err != nil {
			t.Fatal(err)
		}
		return path
	}
	t.Run("refused_differing_targets", func(t *testing.T) {
		path := write(t, `routing:
  failover:
    enabled: true
  targets:
    old:
      - provider: p1
      - provider: p2
        model_override: new
`)
		if _, err := Load(path); err == nil || !strings.Contains(err.Error(), "alias-target-guard") || !strings.Contains(err.Error(), `"old"`) {
			t.Fatalf("Load() = %v; want the [same-name, override] alias refused", err)
		}
	})
	t.Run("refused_model_map_mix", func(t *testing.T) {
		path := write(t, `model_map:
  old: p1
routing:
  targets:
    old:
      - provider: p2
        model_override: new
`)
		if _, err := Load(path); err == nil || !strings.Contains(err.Error(), "alias-target-guard") || !strings.Contains(err.Error(), `"old"`) {
			t.Fatalf("Load() = %v; want the model_map mix refused", err)
		}
	})
	t.Run("allowed_same_override", func(t *testing.T) {
		path := write(t, `routing:
  failover:
    enabled: true
  targets:
    old:
      - provider: p1
        model_override: new
      - provider: p2
        model_override: new
`)
		if _, err := Load(path); err != nil {
			t.Fatalf("Load() = %v; want the same-override alias loaded", err)
		}
	})
}
