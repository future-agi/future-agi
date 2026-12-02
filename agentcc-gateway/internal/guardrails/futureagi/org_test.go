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
			if strings.Contains(g.baseURL, "gateway.example.com") {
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

func TestFutureAGIForOrgDefaultURLGetsNoGatewayKeys(t *testing.T) {
	setGatewayEnv(t)

	g := NewForOrg("org-check", map[string]interface{}{"provider": "futureagi", "eval_id": "15"}, false)
	if g.baseURL != defaultBaseURL {
		t.Errorf("baseURL = %q, want %q", g.baseURL, defaultBaseURL)
	}
	if g.apiKey != "" || g.secretKey != "" {
		t.Errorf("keys = %q/%q, want none", g.apiKey, g.secretKey)
	}
}

func TestFutureAGIForOrgRefusesInternalAddresses(t *testing.T) {
	var hits atomic.Int32
	local := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
	}))
	defer local.Close()

	for _, allowPrivate := range []bool{false, true} {
		for _, base := range []string{local.URL, "http://169.254.169.254"} {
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
			if !strings.Contains(result.Message, "not allowed") {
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
	g := New("operator-check", map[string]interface{}{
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

	// Missing keys come from FI_API_KEY and FI_SECRET_KEY.
	g = New("operator-check", map[string]interface{}{
		"provider": "futureagi", "eval_id": "15", "base_url": srv.URL,
	})
	if result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")})); !result.Pass {
		t.Fatalf("expected pass, got %q", result.Message)
	}
	if s := <-got; s.apiKey != "gateway-api-key" || s.secretKey != "gateway-secret-key" {
		t.Errorf("headers = %+v, want the FI_* values", s)
	}
}
