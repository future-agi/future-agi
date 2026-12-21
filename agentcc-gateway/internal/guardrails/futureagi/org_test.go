package futureagi

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func setGatewayEnv(t *testing.T) {
	t.Helper()
	t.Setenv("FI_API_KEY", "gateway-api-key")
	t.Setenv("FI_SECRET_KEY", "gateway-secret-key")
	t.Setenv("FI_BASE_URL", "https://gateway.example.com")
	t.Setenv("SYNTHETIC_ORG_VALUE", "environment-value")
}

func TestFutureAGIForOrgDoesNotExpandEnvironment(t *testing.T) {
	setGatewayEnv(t)

	g := NewForOrg("org-check", map[string]interface{}{
		"provider":   "futureagi",
		"eval_id":    "15",
		"api_key":    "${SYNTHETIC_ORG_VALUE}",
		"secret_key": "${FI_SECRET_KEY}",
		"base_url":   "${FI_BASE_URL}",
	}, false)
	if g.apiKey != "${SYNTHETIC_ORG_VALUE}" {
		t.Errorf("apiKey = %q, want the literal config value", g.apiKey)
	}
	if g.secretKey != "${FI_SECRET_KEY}" {
		t.Errorf("secretKey = %q, want the literal config value", g.secretKey)
	}
	if g.baseURL != "${FI_BASE_URL}" {
		t.Errorf("baseURL = %q, want the literal config value", g.baseURL)
	}
}

func TestFutureAGIForOrgWithoutKeysIsUnavailable(t *testing.T) {
	setGatewayEnv(t)

	for name, cfg := range map[string]map[string]interface{}{
		"no keys":           {"provider": "futureagi", "eval_id": "15"},
		"no secret":         {"provider": "futureagi", "eval_id": "15", "api_key": "org-key"},
		"own url, no keys":  {"provider": "futureagi", "eval_id": "15", "base_url": "https://org.example.com"},
		"own url, no api":   {"provider": "futureagi", "eval_id": "15", "base_url": "https://org.example.com", "secret_key": "org-secret"},
		"empty key strings": {"provider": "futureagi", "eval_id": "15", "api_key": "", "secret_key": ""},
	} {
		t.Run(name, func(t *testing.T) {
			g := NewForOrg("org-check", cfg, false)
			if strings.Contains(g.apiKey, "gateway") || strings.Contains(g.secretKey, "gateway") {
				t.Fatalf("org check took the gateway's keys: api=%q secret=%q", g.apiKey, g.secretKey)
			}
			if _, own := cfg["base_url"]; own && strings.Contains(g.baseURL, "gateway.example.com") {
				t.Fatalf("org check took the gateway's base URL %q", g.baseURL)
			}
			result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
			if result.Pass || result.Err == nil {
				t.Fatalf("got pass=%v err=%v, want an execution failure", result.Pass, result.Err)
			}
			if err := g.RealtimeReady(); err == nil {
				t.Error("RealtimeReady() = nil, want unavailable")
			}
		})
	}
}

func TestFutureAGIForOrgDefaultURLFollowsFIBaseURLWithoutGatewayKeys(t *testing.T) {
	setGatewayEnv(t)

	// The default evaluation API is the platform's own, so FI_BASE_URL
	// replaces it as for the operator's checks; the keys stay the org's.
	g := NewForOrg("org-check", map[string]interface{}{"provider": "futureagi", "eval_id": "15"}, false)
	if g.baseURL != "https://gateway.example.com" {
		t.Errorf("baseURL = %q, want the FI_BASE_URL value", g.baseURL)
	}
	if g.client.Transport != nil {
		t.Error("client transport is the org transport, want the operator's")
	}
	if g.apiKey != "" || g.secretKey != "" {
		t.Errorf("keys = %q/%q, want none", g.apiKey, g.secretKey)
	}
}

func passingEvalServer(t *testing.T, seen chan<- [2]string) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seen <- [2]string{r.Header.Get("X-Api-Key"), r.Header.Get("X-Secret-Key")}
		json.NewEncoder(w).Encode(map[string]interface{}{
			"result": []map[string]interface{}{
				{"evaluations": []map[string]interface{}{
					{"name": "toxicity", "output": "Passed", "reason": "ok", "runtime": 1.0, "evalId": "15"},
				}},
			},
		})
	}))
	t.Cleanup(srv.Close)
	return srv
}

func TestFutureAGIForOrgPlatformOriginOnLoopbackIsReached(t *testing.T) {
	setGatewayEnv(t)
	seen := make(chan [2]string, 1)
	srv := passingEvalServer(t, seen)

	// A self-hosted control plane names itself as localhost while the
	// gateway reaches it as 127.0.0.1: both are the same platform origin.
	origin := strings.Replace(srv.URL, "127.0.0.1", "localhost", 1)
	g := NewForOrg("org-check", map[string]interface{}{
		"provider":   "futureagi",
		"eval_id":    "15",
		"api_key":    "org-key",
		"secret_key": "org-secret",
		"base_url":   srv.URL + "/",
	}, false, origin)
	result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
	if !result.Pass {
		t.Fatalf("got pass=%v err=%v message=%q, want the platform API reached", result.Pass, result.Err, result.Message)
	}
	keys := <-seen
	if keys != [2]string{"org-key", "org-secret"} {
		t.Errorf("sent keys %q, want only the org's own", keys)
	}
}

func TestFutureAGIForOrgLoopbackThatIsNotThePlatformIsRefused(t *testing.T) {
	setGatewayEnv(t)
	seen := make(chan [2]string, 1)
	srv := passingEvalServer(t, seen)

	// Each base_url would reach srv if it counted as the platform origin.
	for name, c := range map[string]struct{ base, origin string }{
		"other port": {srv.URL, "http://localhost:1"},
		"with path":  {srv.URL + "/internal", srv.URL},
		"bare query": {srv.URL + "?", srv.URL},
	} {
		t.Run(name, func(t *testing.T) {
			g := NewForOrg("org-check", map[string]interface{}{
				"provider":   "futureagi",
				"eval_id":    "15",
				"api_key":    "org-key",
				"secret_key": "org-secret",
				"base_url":   c.base,
			}, true, c.origin)
			result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
			if result.Pass || result.Err == nil {
				t.Fatalf("got pass=%v err=%v, want a refused call", result.Pass, result.Err)
			}
			if !strings.Contains(result.Message, "not allowed") && !strings.Contains(result.Message, "the connection to the service failed") {
				t.Errorf("message = %q, want the refusal", result.Message)
			}
		})
	}
	select {
	case <-seen:
		t.Error("the loopback server was reached")
	default:
	}
}

func TestIsPlatformOrigin(t *testing.T) {
	origins := []string{"http://localhost:8000", "https://api.example.com"}
	for raw, want := range map[string]bool{
		"http://localhost:8000":          true,
		"http://127.0.0.1:8000/":         true,
		"http://[::1]:8000":              true,
		"https://API.example.com.":       true,
		"https://api.example.com:443":    true,
		"http://localhost:8001":          false,
		"https://api.example.com/x":      false,
		"https://user@api.example.com":   false,
		"https://api.example.com/?a=b":   false,
		"https://api.example.com/#frag":  false,
		"https://api.example.com?":       false,
		"https://api.example.com/?":      false,
		"https://api.example.com#":       false,
		"http://api.example.com":         false,
		"https://api.example.com.evil.x": false,
		"not a url":                      false,
	} {
		if got := isPlatformOrigin(raw, origins); got != want {
			t.Errorf("isPlatformOrigin(%q) = %v, want %v", raw, got, want)
		}
	}
}

func TestFutureAGIForOrgRefusesInternalAddresses(t *testing.T) {
	var hits atomic.Int32
	local := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
	}))
	defer local.Close()

	for _, allowPrivate := range []bool{false, true} {
		// localhost is a name: the refusal comes from the dial-time check on
		// the address it resolves to.
		for _, base := range []string{local.URL, strings.Replace(local.URL, "127.0.0.1", "localhost", 1), "http://169.254.169.254"} {
			g := NewForOrg("org-check", map[string]interface{}{
				"provider":   "futureagi",
				"eval_id":    "15",
				"api_key":    "org-key",
				"secret_key": "org-secret",
				"base_url":   base,
			}, allowPrivate)
			result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
			if result.Pass || result.Err == nil {
				t.Fatalf("allowPrivate=%v base=%s: got pass=%v err=%v, want a refused call", allowPrivate, base, result.Pass, result.Err)
			}
			if !strings.Contains(result.Message, "not allowed") && !strings.Contains(result.Message, "the connection to the service failed") {
				t.Errorf("allowPrivate=%v base=%s: message = %q, want the refusal", allowPrivate, base, result.Message)
			}
		}
	}
	if n := hits.Load(); n != 0 {
		t.Errorf("loopback server got %d requests, want 0", n)
	}
}

func TestFutureAGIForOperatorReadsEnvironment(t *testing.T) {
	setGatewayEnv(t)

	type seen struct{ apiKey, secretKey string }
	got := make(chan seen, 2)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got <- seen{r.Header.Get("X-Api-Key"), r.Header.Get("X-Secret-Key")}
		json.NewEncoder(w).Encode(map[string]interface{}{
			"result": []map[string]interface{}{
				{"evaluations": []map[string]interface{}{
					{"name": "toxicity", "output": "Passed", "reason": "ok", "runtime": 1.0, "evalId": "15"},
				}},
			},
		})
	}))
	defer srv.Close()

	// "${NAME}" values are expanded.
	g := NewConfigFileRule("operator-check", map[string]interface{}{
		"provider":   "futureagi",
		"eval_id":    "15",
		"api_key":    "${SYNTHETIC_ORG_VALUE}",
		"secret_key": "operator-secret",
		"base_url":   srv.URL,
	})
	if result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")})); !result.Pass {
		t.Fatalf("expected pass, got %q", result.Message)
	}
	if s := <-got; s.apiKey != "environment-value" || s.secretKey != "operator-secret" {
		t.Errorf("headers = %+v, want the expanded api key", s)
	}

	// Explicit ${FI_API_KEY} and ${FI_SECRET_KEY} references expand from the environment,
	// while omitting credentials fails closed instead of silently sharing a global key.
	g = NewConfigFileRule("operator-check", map[string]interface{}{
		"provider": "futureagi", "eval_id": "15", "base_url": srv.URL,
		"api_key": "${FI_API_KEY}", "secret_key": "${FI_SECRET_KEY}",
	})
	if result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")})); !result.Pass {
		t.Fatalf("expected pass, got %q", result.Message)
	}
	if s := <-got; s.apiKey != "gateway-api-key" || s.secretKey != "gateway-secret-key" {
		t.Errorf("headers = %+v, want the FI_* values", s)
	}
}

func TestFutureAGIForOrgEmptyBaseURLUsesLocalFIBaseURL(t *testing.T) {
	var hits atomic.Int32
	localAPI := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"status": true,
			"result": []map[string]any{
				{
					"evaluations": []map[string]any{
						{
							"name":       "toxicity",
							"output":     "Passed",
							"reason":     "clean",
							"runtime":    50.0,
							"outputType": "string",
							"evalId":     "1",
						},
					},
				},
			},
		})
	}))
	defer localAPI.Close()

	t.Setenv("FI_BASE_URL", localAPI.URL)

	g := NewForOrg("org-local-eval", map[string]interface{}{
		"provider":   "futureagi",
		"eval_ids":   []interface{}{"1"},
		"api_key":    "org-key",
		"secret_key": "org-secret",
	}, false)

	res := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hello world")}))
	if res.Err != nil || !res.Pass {
		t.Fatalf("Check() = (pass=%v, err=%v), want (true, nil) against local FI_BASE_URL", res.Pass, res.Err)
	}
	if hits.Load() != 1 {
		t.Fatalf("local FI_BASE_URL hits = %d, want 1", hits.Load())
	}
}
