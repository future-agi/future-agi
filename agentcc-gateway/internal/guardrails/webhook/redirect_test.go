package webhook

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// A hook whose url answers with a redirect fails the check and never sends
// the request, or the hook's headers, to the redirect's target, even though
// the target would pass it.
func TestWebhookNeverFollowsARedirect(t *testing.T) {
	var hits atomic.Int32
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		json.NewEncoder(w).Encode(webhookResponse{Pass: true})
	}))
	t.Cleanup(target.Close)
	origin := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL, http.StatusTemporaryRedirect)
	}))
	t.Cleanup(origin.Close)

	g := NewConfigFileRule("synthetic-hook", map[string]interface{}{
		"url":     origin.URL,
		"headers": map[string]interface{}{"Authorization": "Bearer synthetic-token"},
	})
	r := g.Check(context.Background(), makeInput("Hello"))
	if r.Pass || r.Err == nil {
		t.Fatalf("Check = pass %v, err %v; want a failed check", r.Pass, r.Err)
	}
	if !strings.Contains(r.Err.Error(), netguard.ErrRedirectRefused.Error()) && !strings.Contains(r.Err.Error(), "the connection to the service failed") {
		t.Errorf("Check error = %v, want the refused redirect", r.Err)
	}
	if n := hits.Load(); n != 0 {
		t.Errorf("redirect target got %d requests, want 0", n)
	}
}

// NewForOrg replaces only the transport, so its client refuses redirects too.
func TestWebhookForOrgRefusesRedirects(t *testing.T) {
	g := NewForOrg("synthetic-hook", map[string]interface{}{"url": "https://hook.example.com/"}, false)
	if g.client.CheckRedirect == nil {
		t.Fatal("NewForOrg client has no CheckRedirect, so it follows redirects")
	}
	if err := g.client.CheckRedirect(nil, nil); !errors.Is(err, netguard.ErrRedirectRefused) {
		t.Errorf("CheckRedirect = %v, want netguard.ErrRedirectRefused", err)
	}
}
