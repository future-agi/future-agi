package webhook

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

func TestWebhookForOrgRefusesInternalAddresses(t *testing.T) {
	var hits atomic.Int32
	local := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		json.NewEncoder(w).Encode(webhookResponse{Pass: true})
	}))
	defer local.Close()

	targets := []string{
		local.URL,
		// A name: refused by the dial-time check on the address it resolves to.
		strings.Replace(local.URL, "127.0.0.1", "localhost", 1),
		"http://127.0.0.1:9/check",
		"http://169.254.169.254/latest/meta-data/",
		"http://[::1]:9/check",
	}
	for _, allowPrivate := range []bool{false, true} {
		for _, target := range targets {
			g := NewForOrg("org-hook", map[string]interface{}{"url": target}, allowPrivate)
			r := g.Check(context.Background(), makeInput("Hello"))
			if r.Pass || r.Err == nil {
				t.Fatalf("allowPrivate=%v url=%s: got pass=%v err=%v, want a refused call", allowPrivate, target, r.Pass, r.Err)
			}
			if !strings.Contains(r.Message, "not allowed") && !strings.Contains(r.Message, "the connection to the service failed") {
				t.Errorf("allowPrivate=%v url=%s: message = %q, want the refusal", allowPrivate, target, r.Message)
			}
		}
	}
	if n := hits.Load(); n != 0 {
		t.Errorf("loopback server got %d requests, want 0", n)
	}
}

func TestWebhookForOperatorReachesLoopback(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(webhookResponse{Pass: true})
	}))
	defer srv.Close()

	r := NewConfigFileRule("operator-hook", map[string]interface{}{"url": srv.URL}).Check(context.Background(), makeInput("Hello"))
	if !r.Pass || r.Err != nil {
		t.Fatalf("operator webhook: pass=%v err=%v, want pass", r.Pass, r.Err)
	}
}
