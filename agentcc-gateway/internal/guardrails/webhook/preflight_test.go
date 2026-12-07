package webhook

import (
	"context"
	"errors"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
)

// A configured header net/http refuses to send (a name that is not a token, a
// value with a CR, LF or other control character) fails every request before
// it is sent: a configuration problem, reported by ConfigurationProblem,
// RealtimeReady and Check alike, with nothing sent and no value named.
func TestWebhook_UnsendableHeaderIsMisconfigured(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		_, _ = w.Write([]byte(`{"pass":true,"score":0}`))
	}))
	defer srv.Close()
	for _, tc := range []struct {
		name          string
		headers       map[string]interface{}
		misconfigured bool
	}{
		{"name with a space", map[string]interface{}{"X Synthetic": "synthetic-value"}, true},
		{"name with a colon", map[string]interface{}{"X-Synthetic:": "synthetic-value"}, true},
		{"empty name", map[string]interface{}{"": "synthetic-value"}, true},
		{"value with a line break", map[string]interface{}{"Authorization": "Bearer synthetic-value\nX-Injected: 1"}, true},
		{"value with a carriage return", map[string]interface{}{"X-Synthetic": "synthetic-value\r"}, true},
		{"value with a NUL", map[string]interface{}{"X-Synthetic": "synthetic\x00value"}, true},
		{"usable", map[string]interface{}{"Authorization": "Bearer synthetic-value", "X-Synthetic": "tab\tinside"}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			calls.Store(0)
			g := New("test-hook", map[string]interface{}{"url": srv.URL, "headers": tc.headers})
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
			if strings.Contains(result.Message, "synthetic") || strings.Contains(result.Err.Error(), "synthetic") {
				t.Fatalf("failure names a configured value: %q", result.Err)
			}
		})
	}
}

// An organization's webhook whose url names an address its network guard
// refuses before any lookup can never be called: a configuration problem
// when the check is built, not an outage. A name is left to the guard when
// the request is sent; the operator's own webhooks are not guarded.
func TestWebhookForOrgLiteralDestinationIsAConfigurationProblem(t *testing.T) {
	for _, tc := range []struct {
		url                     string
		refused, refusedPrivate bool // allowPrivate false, true
	}{
		{"http://127.0.0.1:9/check", true, true},
		{"http://[::1]:9/check", true, true},
		{"http://169.254.169.254/latest/meta-data/", true, true},
		{"http://metadata.google.internal/check", true, true},
		{"http://192.168.1.9:9/check", true, false},
		{"http://localhost:9/check", false, false},
		{"https://synthetic-host.example.test/check", false, false},
	} {
		for _, allowPrivate := range []bool{false, true} {
			want := tc.refused
			if allowPrivate {
				want = tc.refusedPrivate
			}
			g := NewForOrg("org-hook", map[string]interface{}{"url": tc.url}, allowPrivate)
			if got := knownProblem(g); got != want {
				t.Errorf("url=%s allowPrivate=%v: ConfigurationProblem=%v, want %v", tc.url, allowPrivate, got, want)
			}
			if !want {
				continue
			}
			r := g.Check(context.Background(), makeInput("Hello"))
			if !errors.Is(r.Err, guardrails.ErrGuardrailMisconfigured) || !strings.Contains(r.Message, "not allowed") {
				t.Errorf("url=%s allowPrivate=%v: got %q (%v), want the refusal as a configuration failure", tc.url, allowPrivate, r.Message, r.Err)
			}
		}
		if knownProblem(New("operator-hook", map[string]interface{}{"url": tc.url})) {
			t.Errorf("operator webhook at %s: ConfigurationProblem=true, want it called", tc.url)
		}
	}
}

// The port judged is the one net/http dials. A port marker with no digits
// after it ("host:65536:") parses with no port, but the request drops it and
// dials 65536: such a url, and one with an empty port, is a configuration
// problem with nothing sent, never a dial error fail_open could admit.
func TestWebhookPortIsJudgedAsDialled(t *testing.T) {
	for _, tc := range []struct {
		url           string
		misconfigured bool
	}{
		{"https://synthetic-host.example.test:65536:/check", true},
		{"https://synthetic-host.example.test:65536:", true},
		{"https://synthetic-host.example.test:443:/check", true},
		{"https://synthetic-host.example.test:/check", true},
		{"https://synthetic-host.example.test:65536/check", true},
		{"https://synthetic-host.example.test:65535/check", false},
		{"https://synthetic-host.example.test/check", false},
	} {
		g := New("test-hook", map[string]interface{}{"url": tc.url})
		if got := knownProblem(g); got != tc.misconfigured {
			t.Errorf("%s: ConfigurationProblem=%v, want %v", tc.url, got, tc.misconfigured)
			continue
		}
		if !tc.misconfigured {
			continue
		}
		result := g.Check(context.Background(), makeInput("Test"))
		if result.Pass || !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
			t.Errorf("%s: got pass=%v err=%v, want a configuration failure", tc.url, result.Pass, result.Err)
		}
	}
}

// A retry count up to the largest int is capped, so the attempt count does
// not overflow to none.
func TestWebhookRetryIsCapped(t *testing.T) {
	for _, retry := range []interface{}{math.MaxInt, 1e300} {
		g := New("test-hook", map[string]interface{}{"url": "https://synthetic-host.example.test/check", "retry": retry})
		if g.retry != guardrails.MaxRetries || knownProblem(g) {
			t.Fatalf("retry %v: got %d (problem=%v), want %d and no problem", retry, g.retry, knownProblem(g), guardrails.MaxRetries)
		}
	}
}
