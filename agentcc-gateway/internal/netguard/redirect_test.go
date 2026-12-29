package netguard

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
)

// A client using RefuseRedirect returns ErrRedirectRefused for a redirect and
// never sends anything to the redirect's target.
func TestRefuseRedirectNeverFollows(t *testing.T) {
	var hits atomic.Int32
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
	}))
	t.Cleanup(target.Close)
	origin := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL, http.StatusTemporaryRedirect)
	}))
	t.Cleanup(origin.Close)

	client := &http.Client{CheckRedirect: RefuseRedirect}
	resp, err := client.Get(origin.URL)
	if resp != nil {
		resp.Body.Close()
	}
	if !errors.Is(err, ErrRedirectRefused) {
		t.Fatalf("Get = %v, want ErrRedirectRefused", err)
	}
	if n := hits.Load(); n != 0 {
		t.Errorf("redirect target got %d requests, want 0", n)
	}
}
