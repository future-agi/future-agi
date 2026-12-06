package webhook

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
)

// A webhook whose url is missing, empty or unusable can never be called: a
// configuration failure, which misconfigured_action governs under fail_open.
// Nothing is retried and the message names no configured value.
func TestWebhook_UnusableURLIsMisconfigured(t *testing.T) {
	for name, cfg := range map[string]map[string]interface{}{
		"no config":     nil,
		"no url":        {"method": "POST"},
		"empty url":     {"url": ""},
		"no scheme":     {"url": "synthetic-host.example.test/check"},
		"not http":      {"url": "ftp://synthetic-host.example.test/check"},
		"no host":       {"url": "http:///check"},
		"unparsable":    {"url": "http://synthetic-host.example.test:port/check"},
		"relative path": {"url": "/check"},
	} {
		t.Run(name, func(t *testing.T) {
			g := New("test-hook", cfg)
			g.retry = 2
			result := g.Check(context.Background(), makeInput("Test"))
			if result.Pass || !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
				t.Fatalf("got pass=%v err=%v, want a configuration failure", result.Pass, result.Err)
			}
			if strings.Contains(result.Message, "synthetic-host") || strings.Contains(result.Err.Error(), "synthetic-host") {
				t.Fatalf("failure names the configured url: %q", result.Err)
			}
		})
	}
}

// A webhook with a usable url can still be known never to run: a method
// net/http refuses fails every request before it is sent, and a negative
// retry count makes no attempt. Each is a configuration failure, reported by
// ConfigurationProblem as by Check, and nothing reaches the endpoint. An
// empty method means GET and is called.
func TestWebhook_UnusableMethodOrRetryIsMisconfigured(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		_, _ = w.Write([]byte(`{"pass":true,"score":0}`))
	}))
	defer srv.Close()
	for _, tc := range []struct {
		name          string
		method        string
		retry         int
		misconfigured bool
	}{
		{"method with a space", "PO ST", 0, true},
		{"method with a newline", "POST\n", 0, true},
		{"negative retry", "POST", -1, true},
		{"empty method", "", 0, false},
		{"usable", "POST", 0, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			calls.Store(0)
			g := New("test-hook", map[string]interface{}{"url": srv.URL, "method": tc.method, "retry": tc.retry})
			if got := knownProblem(g); got != tc.misconfigured {
				t.Fatalf("ConfigurationProblem=%v, want %v", got, tc.misconfigured)
			}
			if got := g.RealtimeReady() != nil; got != tc.misconfigured {
				t.Fatalf("RealtimeReady refused=%v, want %v", got, tc.misconfigured)
			}
			result := g.Check(context.Background(), makeInput("Test"))
			if !tc.misconfigured {
				if !result.Pass || calls.Load() != 1 {
					t.Fatalf("got pass=%v err=%v calls=%d, want one call and a pass", result.Pass, result.Err, calls.Load())
				}
				return
			}
			if result.Pass || !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
				t.Fatalf("got pass=%v err=%v, want a configuration failure", result.Pass, result.Err)
			}
			if calls.Load() != 0 {
				t.Fatalf("webhook calls = %d, want none", calls.Load())
			}
		})
	}
}

// An unavailable webhook stays an execution failure, which fail_open may
// admit in either misconfigured_action.
func TestWebhook_UnavailableEndpointIsNotMisconfigured(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.WriteHeader(http.StatusServiceUnavailable)
	}))
	defer srv.Close()

	result := New("test-hook", map[string]interface{}{"url": srv.URL}).Check(context.Background(), makeInput("Test"))
	if result.Pass || result.Err == nil {
		t.Fatal("expected an execution failure")
	}
	if errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
		t.Fatalf("an unavailable webhook reported a configuration failure: %v", result.Err)
	}
	if calls.Load() != 1 {
		t.Fatalf("webhook calls = %d, want 1", calls.Load())
	}
}
