package clickhouse25exporter

import "testing"

func TestExtractEnvironmentAndRelease(t *testing.T) {
	if got := extractEnvironment(
		map[string]string{"deployment.environment": "prod"},
		map[string]any{"deployment.environment": "staging"},
	); got != "prod" {
		t.Fatalf("expected span deployment.environment to win, got %q", got)
	}
	if got := extractEnvironment(
		map[string]string{},
		map[string]any{"deployment.environment.name": "staging"},
	); got != "staging" {
		t.Fatalf("expected resource deployment.environment.name, got %q", got)
	}
	if got := extractEnvironment(map[string]string{}, map[string]any{}); got != "default" {
		t.Fatalf("expected default environment, got %q", got)
	}

	if got := extractRelease(
		map[string]string{"release": "r1", "service.version": "r2"},
		map[string]any{},
	); got != "r1" {
		t.Fatalf("expected release to take precedence over service.version, got %q", got)
	}
	if got := extractRelease(
		map[string]string{},
		map[string]any{"service.version": "2.4.0"},
	); got != "2.4.0" {
		t.Fatalf("expected resource service.version, got %q", got)
	}
	if got := extractRelease(map[string]string{}, map[string]any{}); got != "" {
		t.Fatalf("expected empty release when unset, got %q", got)
	}
}
