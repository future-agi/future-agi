package external

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A check that can never run as configured reports a configuration failure,
// which misconfigured_action governs under fail_open; nothing is sent and the
// message names no configured value.
func TestExternal_ConfigurationErrorsAreMisconfigured(t *testing.T) {
	for name, cfg := range map[string]map[string]interface{}{
		"no provider":         nil,
		"unknown provider":    {"provider": "synthetic-unknown"},
		"endpoint no scheme":  {"provider": "lakera", "api_key": "synthetic-key", "endpoint": "synthetic-host.example.test"},
		"endpoint not http":   {"provider": "lakera", "api_key": "synthetic-key", "endpoint": "ftp://synthetic-host.example.test"},
		"endpoint unparsable": {"provider": "lakera", "api_key": "synthetic-key", "endpoint": "http://synthetic-host.example.test:port"},
		"token url not http":  {"provider": "crowdstrike", "client_id": "synthetic-id", "client_secret": "synthetic-secret", "base_url": "ftp://synthetic-host.example.test"},
	} {
		t.Run(name, func(t *testing.T) {
			g := New("test", cfg)
			g.retry = 2
			result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
			if result.Pass || !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
				t.Fatalf("got pass=%v err=%v, want a configuration failure", result.Pass, result.Err)
			}
			for _, value := range []string{"synthetic-key", "synthetic-secret", "synthetic-host"} {
				if strings.Contains(result.Message, value) || strings.Contains(result.Err.Error(), value) {
					t.Fatalf("failure names a configured value: %q", result.Err)
				}
			}
		})
	}
}

// An unavailable provider stays an execution failure, which fail_open may
// admit.
func TestExternal_UnavailableProviderIsNotMisconfigured(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.WriteHeader(http.StatusServiceUnavailable)
	}))
	defer srv.Close()

	g := New("test", map[string]interface{}{"provider": "lakera", "api_key": "k", "endpoint": srv.URL})
	result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
	if result.Pass || result.Err == nil {
		t.Fatal("expected an execution failure")
	}
	if errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
		t.Fatalf("an unavailable provider reported a configuration failure: %v", result.Err)
	}
	if calls.Load() != 1 {
		t.Fatalf("provider calls = %d, want 1", calls.Load())
	}
}
