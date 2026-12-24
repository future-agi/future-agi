package config

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"gopkg.in/yaml.v3"
)

// Every Helm values file that sets agentccGateway.config must contain only
// fields recognized by agentcc-gateway's Config struct, so typos or retired
// keys (such as rate_limiting.default_rpm) cannot be silently dropped at
// startup.
func TestHelmGatewayConfigsUseOnlyKnownFields(t *testing.T) {
	root := shippedConfigRoot()
	files := []string{
		filepath.Join(root, "deploy", "helm", "futureagi", "values.yaml"),
		filepath.Join(root, "deploy", "helm", "futureagi", "examples", "sizes", "medium.yaml"),
		filepath.Join(root, "deploy", "helm", "futureagi", "examples", "sizes", "large.yaml"),
	}

	for _, path := range files {
		rel, err := filepath.Rel(root, path)
		if err != nil {
			rel = path
		}
		t.Run(rel, func(t *testing.T) {
			raw, err := os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			var values struct {
				AgentccGateway struct {
					Config yaml.Node `yaml:"config"`
				} `yaml:"agentccGateway"`
			}
			if err := yaml.Unmarshal(raw, &values); err != nil {
				t.Fatalf("parse %s: %v", rel, err)
			}
			if values.AgentccGateway.Config.Kind == 0 {
				t.Fatalf("%s does not set agentccGateway.config", rel)
			}
			encoded, err := yaml.Marshal(&values.AgentccGateway.Config)
			if err != nil {
				t.Fatalf("marshal agentccGateway.config from %s: %v", rel, err)
			}
			// Match warnUnreadKeys: replace ${VAR} placeholders so env refs do
			// not cause spurious type errors when strict-decoding into Config.
			text := os.Expand(string(encoded), func(name string) string { return "$" + name })
			dec := yaml.NewDecoder(strings.NewReader(text))
			dec.KnownFields(true)
			cfg := DefaultConfig()
			if err := dec.Decode(cfg); err != nil {
				t.Fatalf("%s agentccGateway.config has unknown or invalid gateway fields: %v", rel, err)
			}
			if !cfg.RateLimiting.Enabled {
				t.Errorf("%s agentccGateway.config.rate_limiting.enabled = false, want true", rel)
			}
		})
	}
}
