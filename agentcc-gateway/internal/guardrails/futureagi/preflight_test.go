package futureagi

import (
	"context"
	"errors"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// One predicate decides ConfigurationProblem and RealtimeReady: a check the
// gateway leaves out of a request under misconfigured_action=warn is never
// one that refuses a speech session instead, and the reverse. Keys or an
// eval_id of whitespace alone, a key net/http cannot send in a header and an
// organization's base_url its network guard refuses are each a configuration
// failure, with nothing sent and no value named.
func TestEvaluationConfigurationProblemMatchesRealtimeReady(t *testing.T) {
	complete := func() map[string]interface{} {
		return map[string]interface{}{"api_key": "synthetic-key", "secret_key": "synthetic-secret", "eval_id": "15", "base_url": "https://synthetic-host.example.test"}
	}
	for _, tc := range []struct {
		name   string
		change func(map[string]interface{})
		want   bool
	}{
		{"complete", func(map[string]interface{}) {}, false},
		{"api_key of whitespace", func(c map[string]interface{}) { c["api_key"] = "   " }, true},
		{"secret_key of whitespace", func(c map[string]interface{}) { c["secret_key"] = "\t" }, true},
		{"eval_id of whitespace", func(c map[string]interface{}) { c["eval_ids"] = []interface{}{"15", " "} }, true},
		{"api_key with a line break", func(c map[string]interface{}) { c["api_key"] = "synthetic-key\nX-Injected: 1" }, true},
		{"secret_key with a carriage return", func(c map[string]interface{}) { c["secret_key"] = "synthetic-secret\r" }, true},
		{"base_url on loopback", func(c map[string]interface{}) { c["base_url"] = "http://127.0.0.1:9" }, true},
		{"base_url on a metadata address", func(c map[string]interface{}) { c["base_url"] = "http://169.254.169.254" }, true},
		{"base_url on a private address", func(c map[string]interface{}) { c["base_url"] = "http://10.0.0.5:9" }, true},
		{"base_url named localhost", func(c map[string]interface{}) { c["base_url"] = "http://localhost:9" }, false},
		{"negative retry", func(c map[string]interface{}) { c["retry"] = -1 }, true},
		{"largest retry", func(c map[string]interface{}) { c["retry"] = math.MaxInt }, false},
		// A port outside 1-65535 parses but can never be dialled.
		{"base_url port 65536", func(c map[string]interface{}) { c["base_url"] = "https://synthetic-host.example.test:65536" }, true},
		{"base_url port 0", func(c map[string]interface{}) { c["base_url"] = "https://synthetic-host.example.test:0" }, true},
		{"base_url port 99999", func(c map[string]interface{}) { c["base_url"] = "https://synthetic-host.example.test:99999/proxy" }, true},
		{"base_url port 65535", func(c map[string]interface{}) { c["base_url"] = "https://synthetic-host.example.test:65535" }, false},
		// A port marker with no digits after it parses with no port, but the
		// request drops it and dials what is before it: refused outright.
		{"base_url port 65536 with a trailing colon", func(c map[string]interface{}) { c["base_url"] = "https://synthetic-host.example.test:65536:" }, true},
		{"base_url port 65536 with a trailing colon and a path", func(c map[string]interface{}) { c["base_url"] = "https://synthetic-host.example.test:65536:/proxy" }, true},
		{"base_url with an empty port", func(c map[string]interface{}) { c["base_url"] = "https://synthetic-host.example.test:" }, true},
		// A fragment is never sent; the path joined after it would be part of it.
		{"base_url with a fragment", func(c map[string]interface{}) { c["base_url"] = "https://synthetic-host.example.test/proxy#synthetic" }, true},
		{"base_url with an empty fragment", func(c map[string]interface{}) { c["base_url"] = "https://synthetic-host.example.test#" }, true},
		// A query is kept, after the joined path (see TestEvaluationURLKeepsTheBaseQuery).
		{"base_url with a query", func(c map[string]interface{}) { c["base_url"] = "https://synthetic-host.example.test/proxy?space=synthetic" }, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := complete()
			tc.change(cfg)
			g := NewForOrg("check", cfg, false)
			c, ok := guardrails.Guardrail(g).(guardrails.ConfigurationProblemCheck)
			if got := ok && c.ConfigurationProblem(); got != tc.want {
				t.Fatalf("ConfigurationProblem=%v, want %v", got, tc.want)
			}
			if got := g.RealtimeReady() != nil; got != tc.want {
				t.Fatalf("RealtimeReady refused=%v, ConfigurationProblem=%v: they must agree", got, tc.want)
			}
			if !tc.want {
				return
			}
			result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
			if result.Pass || !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
				t.Fatalf("got pass=%v err=%v, want a configuration failure", result.Pass, result.Err)
			}
			if strings.Contains(result.Message, "synthetic") || strings.Contains(result.Err.Error(), "synthetic") {
				t.Fatalf("failure names a configured value: %q", result.Err)
			}
		})
	}
}

// An organization may allow private addresses; a base_url on one is then
// called, while loopback and metadata addresses stay refused.
func TestEvaluationForOrgAllowPrivate(t *testing.T) {
	for _, tc := range []struct {
		base string
		want bool
	}{
		{"http://10.0.0.5:9", false},
		{"http://127.0.0.1:9", true},
		{"http://169.254.169.254", true},
	} {
		g := NewForOrg("check", map[string]interface{}{"api_key": "synthetic-key", "secret_key": "synthetic-secret", "eval_id": "15", "base_url": tc.base}, true)
		if got := g.ConfigurationProblem(); got != tc.want {
			t.Errorf("%s: ConfigurationProblem=%v, want %v", tc.base, got, tc.want)
		}
	}
}

// The operator's own checks, and an organization's that names the platform's
// own API, are not held to the organization's network guard.
func TestEvaluationUnguardedChecksAreNotRefusedByAddress(t *testing.T) {
	cfg := map[string]interface{}{"api_key": "synthetic-key", "secret_key": "synthetic-secret", "eval_id": "15", "base_url": "http://127.0.0.1:8000"}
	if g := New("check", cfg); g.ConfigurationProblem() {
		t.Error("operator check: ConfigurationProblem=true, want it called")
	}
	if g := NewForOrg("check", cfg, false, "http://localhost:8000"); g.ConfigurationProblem() {
		t.Error("platform origin: ConfigurationProblem=true, want it called")
	}
}

// The evaluation path is joined onto base_url's path, and base_url's query
// stays the query: joined as text, "?space=x" + "/sdk/api/v1/eval/" put the
// path inside the query, so the URL sent was not the one judged.
func TestEvaluationURLKeepsTheBaseQuery(t *testing.T) {
	for _, tc := range []struct{ base, want string }{
		{"https://synthetic-host.example.test", "https://synthetic-host.example.test/sdk/api/v1/eval/"},
		{"https://synthetic-host.example.test/", "https://synthetic-host.example.test/sdk/api/v1/eval/"},
		{"https://synthetic-host.example.test/proxy/", "https://synthetic-host.example.test/proxy/sdk/api/v1/eval/"},
		{"https://synthetic-host.example.test?space=synthetic", "https://synthetic-host.example.test/sdk/api/v1/eval/?space=synthetic"},
		{"https://synthetic-host.example.test/proxy?space=synthetic&x=1", "https://synthetic-host.example.test/proxy/sdk/api/v1/eval/?space=synthetic&x=1"},
	} {
		if got, ok := evalURL(tc.base); !ok || got != tc.want {
			t.Errorf("evalURL(%q) = %q, %v; want %q", tc.base, got, ok, tc.want)
		}
	}

	var gotPath, gotQuery string
	var mu sync.Mutex
	api := &singleTemplateAPI{verdicts: map[string]string{"15": "Passed"}}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		gotPath, gotQuery = r.URL.Path, r.URL.RawQuery
		mu.Unlock()
		api.ServeHTTP(w, r)
	}))
	defer srv.Close()
	g := New("check", map[string]interface{}{
		"api_key": "synthetic-key", "secret_key": "synthetic-secret", "eval_id": "15",
		"base_url": srv.URL + "/proxy?space=synthetic",
	})
	result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
	if result.Err != nil || !result.Pass {
		t.Fatalf("got pass=%v err=%v, want the check called and passed", result.Pass, result.Err)
	}
	mu.Lock()
	defer mu.Unlock()
	if gotPath != "/proxy/sdk/api/v1/eval/" || gotQuery != "space=synthetic" {
		t.Fatalf("request path %q query %q, want /proxy/sdk/api/v1/eval/ and space=synthetic", gotPath, gotQuery)
	}
}

// A retry count up to the largest int is capped, so the attempt count does
// not overflow to none.
func TestEvaluationRetryIsCapped(t *testing.T) {
	for _, retry := range []interface{}{math.MaxInt, 1e300} {
		g := NewForOrg("check", map[string]interface{}{"api_key": "synthetic-key", "secret_key": "synthetic-secret", "eval_id": "15", "retry": retry}, false)
		if g.retry != guardrails.MaxRetries {
			t.Fatalf("retry %v: got %d, want %d", retry, g.retry, guardrails.MaxRetries)
		}
	}
}
