package config

import (
	"strings"
	"testing"
)

// The Standalone install runs the API in the gateway's own container and wires
// the gateway to it through the environment, since the gateway reads a config
// file the operator mounts. The environment fills mcp.django.base_url only when
// the file leaves it empty; a value the operator wrote is never replaced.
func TestMCPDjangoBaseURLFromEnv(t *testing.T) {
	t.Setenv(EnvMCPStateKeys, "")
	t.Setenv(EnvMCPDjangoSecret, "")

	t.Setenv(EnvMCPDjangoBaseURL, "http://127.0.0.1:8000")
	c, err := loadYAML(t, "mcp:\n  state_keys: [\""+testStateKey+"\"]\n")
	if err != nil {
		t.Fatal(err)
	}
	if c.MCP.Django.BaseURL != "http://127.0.0.1:8000" {
		t.Errorf("%s did not set mcp.django.base_url: %q", EnvMCPDjangoBaseURL, c.MCP.Django.BaseURL)
	}

	c, err = loadYAML(t, "mcp:\n  state_keys: [\""+testStateKey+"\"]\n  django:\n    base_url: http://django.local\n")
	if err != nil {
		t.Fatal(err)
	}
	if c.MCP.Django.BaseURL != "http://django.local" {
		t.Errorf("the environment replaced the file's mcp.django.base_url: %q", c.MCP.Django.BaseURL)
	}

	t.Setenv(EnvMCPDjangoBaseURL, "")
	c, err = loadYAML(t, "mcp:\n  state_keys: [\""+testStateKey+"\"]\n")
	if err != nil {
		t.Fatal(err)
	}
	if c.MCP.Django.BaseURL != "" {
		t.Errorf("an empty %s set mcp.django.base_url: %q", EnvMCPDjangoBaseURL, c.MCP.Django.BaseURL)
	}
}

func TestMCPDjangoBaseURLFromEnvIsChecked(t *testing.T) {
	t.Setenv(EnvMCPStateKeys, "")
	t.Setenv(EnvMCPDjangoSecret, "")
	t.Setenv(EnvMCPDjangoBaseURL, "not a url")
	_, err := loadYAML(t, "mcp:\n  state_keys: [\""+testStateKey+"\"]\n")
	if err == nil || !strings.Contains(err.Error(), "mcp.django.base_url") {
		t.Errorf("Load = %v, want a refusal naming mcp.django.base_url", err)
	}
}
