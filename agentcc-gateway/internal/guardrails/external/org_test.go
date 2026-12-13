package external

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

func TestExternalForOrgRefusesInternalAddresses(t *testing.T) {
	var hits atomic.Int32
	local := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		json.NewEncoder(w).Encode(map[string]interface{}{"access_token": "synthetic", "expires_in": 1799})
	}))
	defer local.Close()

	for _, allowPrivate := range []bool{false, true} {
		for _, cfg := range []map[string]interface{}{
			{"provider": "lakera", "api_key": "synthetic", "endpoint": local.URL},
			// A name: refused by the dial-time check on the address it resolves to.
			{"provider": "lakera", "api_key": "synthetic", "endpoint": strings.Replace(local.URL, "127.0.0.1", "localhost", 1)},
			{"provider": "lakera", "api_key": "synthetic", "endpoint": "http://169.254.169.254/latest/meta-data/"},
			{"provider": "crowdstrike", "client_id": "id", "client_secret": "synthetic", "base_url": local.URL},
		} {
			g := NewForOrg("org-check", cfg, allowPrivate)
			result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
			if result.Pass || result.Err == nil {
				t.Fatalf("allowPrivate=%v cfg=%v: got pass=%v err=%v, want a refused call", allowPrivate, cfg, result.Pass, result.Err)
			}
			if !strings.Contains(result.Message, "not allowed") && !strings.Contains(result.Message, "the connection to the service failed") {
				t.Errorf("allowPrivate=%v cfg=%v: message = %q, want the refusal", allowPrivate, cfg, result.Message)
			}
		}
	}
	if n := hits.Load(); n != 0 {
		t.Errorf("loopback server got %d requests, want 0", n)
	}
}

func TestExternalForOrgDoesNotReadEnvironment(t *testing.T) {
	t.Setenv("SYNTHETIC_GUARDRAIL_KEY", "environment-value")
	t.Setenv("SYNTHETIC_GUARDRAIL_URL", "https://env.example.com/guard")

	g := NewForOrg("org-check", map[string]interface{}{
		"provider": "lakera",
		"api_key":  "${SYNTHETIC_GUARDRAIL_KEY}",
		"endpoint": "${SYNTHETIC_GUARDRAIL_URL}",
	}, false)
	if g.configErr != nil {
		// Rejecting env references outright in org config is stricter than keeping them literal.
		res := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
		if res.Pass {
			t.Fatal("expected check with org env reference to fail closed")
		}
		return
	}
	a, ok := g.adapter.(*lakeraAdapter)
	if !ok {
		t.Fatalf("adapter = %T, want *lakeraAdapter", g.adapter)
	}
	if a.apiKey != "${SYNTHETIC_GUARDRAIL_KEY}" {
		t.Errorf("apiKey = %q, want the literal config value", a.apiKey)
	}
	if a.endpoint != "${SYNTHETIC_GUARDRAIL_URL}" {
		t.Errorf("endpoint = %q, want the literal config value", a.endpoint)
	}
}

func TestExternalForOperatorExpandsEnvironment(t *testing.T) {
	t.Setenv("SYNTHETIC_GUARDRAIL_KEY", "environment-value")

	var gotAuth string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("Authorization")
		json.NewEncoder(w).Encode(map[string]interface{}{"flagged": false})
	}))
	defer srv.Close()

	g := NewConfigFileRule("operator-check", map[string]interface{}{
		"provider": "lakera",
		"api_key":  "${SYNTHETIC_GUARDRAIL_KEY}",
		"endpoint": srv.URL,
	})
	g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
	if gotAuth != "Bearer environment-value" {
		t.Errorf("Authorization = %q, want the expanded environment value", gotAuth)
	}
}
