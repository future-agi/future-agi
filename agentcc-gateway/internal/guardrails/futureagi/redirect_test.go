package futureagi

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// The platform's own evaluation API is reached without the org transport, and
// still no redirect is followed, so the keys never reach another host, even
// one that would pass the check.
func TestFutureAGIForOrgNeverFollowsARedirect(t *testing.T) {
	setGatewayEnv(t)
	seen := make(chan [2]string, 1)
	target := passingEvalServer(t, seen)
	origin := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL+r.URL.Path, http.StatusTemporaryRedirect)
	}))
	t.Cleanup(origin.Close)

	g := NewForOrg("org-check", map[string]interface{}{
		"provider":   "futureagi",
		"eval_id":    "15",
		"api_key":    "org-key",
		"secret_key": "org-secret",
		"base_url":   origin.URL,
	}, false, origin.URL)
	if g.client.Transport != nil {
		t.Fatal("client transport is the org transport, want the platform's")
	}
	result := g.Check(context.Background(), makeInput([]models.Message{makeMsg("user", "hi")}))
	if result.Pass || result.Err == nil {
		t.Fatalf("got pass=%v err=%v, want an execution failure", result.Pass, result.Err)
	}
	if !strings.Contains(result.Err.Error(), netguard.ErrRedirectRefused.Error()) && !strings.Contains(result.Err.Error(), "the connection to the service failed") {
		t.Errorf("Check error = %v, want the refused redirect", result.Err)
	}
	if len(seen) != 0 {
		t.Errorf("the redirect target received keys %q", <-seen)
	}
}
