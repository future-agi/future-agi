package middleware

import (
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

// holdSlot sends one counted request through h and returns once its handler
// runs; the request keeps the gate's only slot until its handler is released.
func holdSlot(t *testing.T, h http.Handler, started <-chan struct{}) <-chan int {
	t.Helper()
	done := make(chan int, 1)
	go func() {
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil))
		done <- rr.Code
	}()
	select {
	case <-started:
	case <-time.After(5 * time.Second):
		t.Fatal("slot holder never reached the handler")
	}
	return done
}

func TestMaxInFlightNeverShedsTheControlPlane(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/chat/completions" {
			close(started)
			<-release
		}
		w.WriteHeader(http.StatusOK)
	})
	h := MaxInFlight(1)(next)
	done := holdSlot(t, h, started)

	for _, tc := range []struct{ method, path string }{
		{http.MethodDelete, "/-/keys/key-123"},
		{http.MethodPost, "/-/keys/sync"},
		{http.MethodPut, "/-/orgs/org-1/config"},
		{http.MethodPost, "/-/reload"},
		{http.MethodGet, "/-/metrics"},
		{http.MethodGet, "/-/health"},
	} {
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, httptest.NewRequest(tc.method, tc.path, nil))
		if rr.Code != http.StatusOK {
			t.Errorf("%s %s on a saturated gate = %d %s, want 200", tc.method, tc.path, rr.Code, rr.Body.String())
		}
	}

	// Paths that only resemble the control plane are still counted: one
	// that merely contains /-/, and one whose canonical form is a data-plane
	// path.
	for _, path := range []string{"/v1/-/keys", "/-/../v1/chat/completions"} {
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, httptest.NewRequest(http.MethodPost, path, nil))
		if rr.Code != http.StatusServiceUnavailable {
			t.Errorf("POST %s on a saturated gate = %d, want 503", path, rr.Code)
		}
	}

	close(release)
	if code := <-done; code != http.StatusOK {
		t.Fatalf("slot holder status = %d, want 200", code)
	}
}

func TestMaxInFlightDoesNotCountExemptSessions(t *testing.T) {
	sessionOpen := make(chan struct{})
	closeSession := make(chan struct{})
	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/session" {
			sessionOpen <- struct{}{}
			<-closeSession
		}
		w.WriteHeader(http.StatusOK)
	})
	isSession := func(r *http.Request) bool { return r.Method == http.MethodGet && r.URL.Path == "/session" }
	h := MaxInFlight(1, isSession)(next)

	// More open sessions than the gate has slots: none is refused, and while
	// they stay open an ordinary request still gets the one slot.
	const sessions = 3
	sessionCodes := make(chan int, sessions)
	for i := 0; i < sessions; i++ {
		go func() {
			rr := httptest.NewRecorder()
			h.ServeHTTP(rr, httptest.NewRequest(http.MethodGet, "/session", nil))
			sessionCodes <- rr.Code
		}()
		select {
		case <-sessionOpen:
		case code := <-sessionCodes:
			t.Fatalf("session %d refused with %d while the gate was idle", i, code)
		case <-time.After(5 * time.Second):
			t.Fatalf("session %d never opened", i)
		}
	}

	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil))
	if rr.Code != http.StatusOK {
		t.Fatalf("request with %d sessions open = %d %s, want 200", sessions, rr.Code, rr.Body.String())
	}

	// The exemption is the predicate's, not the path's: a POST to the same
	// path is an ordinary request and is shed once the slot is taken.
	started := make(chan struct{})
	release := make(chan struct{})
	gated := MaxInFlight(1, isSession)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/chat/completions" {
			close(started)
			<-release
		}
		w.WriteHeader(http.StatusOK)
	}))
	done := holdSlot(t, gated, started)
	rrPost := httptest.NewRecorder()
	gated.ServeHTTP(rrPost, httptest.NewRequest(http.MethodPost, "/session", nil))
	if rrPost.Code != http.StatusServiceUnavailable {
		t.Errorf("POST /session on a saturated gate = %d, want 503", rrPost.Code)
	}
	rrGet := httptest.NewRecorder()
	gated.ServeHTTP(rrGet, httptest.NewRequest(http.MethodGet, "/session-other", nil))
	if rrGet.Code != http.StatusServiceUnavailable {
		t.Errorf("GET /session-other on a saturated gate = %d, want 503", rrGet.Code)
	}
	close(release)
	<-done

	close(closeSession)
	for i := 0; i < sessions; i++ {
		if code := <-sessionCodes; code != http.StatusOK {
			t.Errorf("session status = %d, want 200", code)
		}
	}
}
