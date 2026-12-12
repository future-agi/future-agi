package external

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// redirectTo starts a server that answers every request with a redirect to
// the same path on target.
func redirectTo(t *testing.T, target *httptest.Server) *httptest.Server {
	t.Helper()
	origin := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL+r.URL.Path, http.StatusTemporaryRedirect)
	}))
	t.Cleanup(origin.Close)
	return origin
}

// A check whose endpoint answers with a redirect fails and never sends the
// text or the key to the redirect's target, even one that would pass it.
func TestExternalNeverFollowsARedirect(t *testing.T) {
	var hits atomic.Int32
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		json.NewEncoder(w).Encode(map[string]interface{}{
			"flagged":         false,
			"categories":      map[string]bool{"prompt_injection": false},
			"category_scores": map[string]float64{"prompt_injection": 0.01},
		})
	}))
	t.Cleanup(target.Close)
	origin := redirectTo(t, target)

	g := NewConfigFileRule("synthetic-lakera", map[string]interface{}{
		"provider": "lakera", "api_key": "synthetic-key", "endpoint": origin.URL,
	})
	result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hello")}))
	if result.Pass {
		t.Fatal("expected a failed check")
	}
	if !strings.Contains(result.Message, netguard.ErrRedirectRefused.Error()) && !strings.Contains(result.Message, "the connection to the service failed") {
		t.Errorf("message = %q, want the refused redirect", result.Message)
	}
	if n := hits.Load(); n != 0 {
		t.Errorf("redirect target got %d requests, want 0", n)
	}
}

// The CrowdStrike token request sends the client secret, so it never follows
// a redirect either.
func TestCrowdStrikeTokenRequestNeverFollowsARedirect(t *testing.T) {
	var hits atomic.Int32
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		if r.URL.Path == "/oauth2/token" {
			json.NewEncoder(w).Encode(map[string]interface{}{"access_token": "synthetic-token", "expires_in": 1799})
			return
		}
		json.NewEncoder(w).Encode(map[string]interface{}{"result": map[string]interface{}{"blocked": false}})
	}))
	t.Cleanup(target.Close)
	origin := redirectTo(t, target)

	g := NewConfigFileRule("synthetic-crowdstrike", map[string]interface{}{
		"provider": "crowdstrike", "client_id": "synthetic-id", "client_secret": "synthetic-secret", "base_url": origin.URL,
	})
	result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
	if result.Pass {
		t.Fatal("expected a failed check")
	}
	if !strings.Contains(result.Message, "the connection to the service failed") &&
		(!strings.Contains(result.Message, "crowdstrike auth failed") || !strings.Contains(result.Message, netguard.ErrRedirectRefused.Error())) {
		t.Errorf("message = %q, want the refused token redirect", result.Message)
	}
	if n := hits.Load(); n != 0 {
		t.Errorf("redirect target got %d requests, want 0", n)
	}
}

// NewForOrg only sets the transport, so its client refuses redirects too.
func TestExternalForOrgRefusesRedirects(t *testing.T) {
	g := NewForOrg("synthetic-lakera", map[string]interface{}{
		"provider": "lakera", "api_key": "synthetic-key", "endpoint": "https://guard.example.com/",
	}, false)
	if g.client.CheckRedirect == nil {
		t.Fatal("NewForOrg client has no CheckRedirect, so it follows redirects")
	}
	if err := g.client.CheckRedirect(nil, nil); !errors.Is(err, netguard.ErrRedirectRefused) {
		t.Errorf("CheckRedirect = %v, want netguard.ErrRedirectRefused", err)
	}
}
