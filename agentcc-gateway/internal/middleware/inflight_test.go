package middleware

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestInFlightLimitShedsWith503AndRetryAfter(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/healthz" {
			w.WriteHeader(http.StatusOK)
			return
		}
		close(started)
		<-release
		w.WriteHeader(http.StatusOK)
	})
	h := InFlightLimit(1, nil)(next)

	done := make(chan int, 1)
	go func() {
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil))
		done <- rr.Code
	}()
	<-started

	rr2 := httptest.NewRecorder()
	h.ServeHTTP(rr2, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil))
	if rr2.Code != http.StatusServiceUnavailable {
		t.Fatalf("saturated status = %d, want 503", rr2.Code)
	}
	if got := rr2.Header().Get("Retry-After"); got != "1" {
		t.Fatalf("Retry-After = %q, want 1", got)
	}
	if !strings.Contains(rr2.Body.String(), "server_overloaded") {
		t.Fatalf("body = %s, want server_overloaded", rr2.Body.String())
	}

	rrHealth := httptest.NewRecorder()
	h.ServeHTTP(rrHealth, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rrHealth.Code != http.StatusOK {
		t.Fatalf("/healthz status = %d, want 200", rrHealth.Code)
	}

	close(release)
	if code := <-done; code != http.StatusOK {
		t.Fatalf("first request status = %d, want 200", code)
	}
}

// holdSlot sends one counted request through h and returns once its handler
// runs; the request keeps the gate's only slot until release is closed.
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

func TestInFlightLimitNeverShedsTheControlPlane(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/chat/completions" {
			close(started)
			<-release
		}
		w.WriteHeader(http.StatusOK)
	})
	h := InFlightLimit(1, nil)(next)
	done := holdSlot(t, h, started)

	for _, tc := range []struct{ method, path string }{
		{http.MethodDelete, "/-/keys/key-123"},
		{http.MethodPost, "/-/keys/sync"},
		{http.MethodPut, "/-/orgs/org-1/config"},
		{http.MethodPost, "/-/reload"},
		{http.MethodGet, "/-/metrics"},
		{http.MethodGet, "/-/telemetry-drops"},
	} {
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, httptest.NewRequest(tc.method, tc.path, nil))
		if rr.Code != http.StatusOK {
			t.Errorf("%s %s on a saturated gate = %d %s, want 200", tc.method, tc.path, rr.Code, rr.Body.String())
		}
	}

	// A path that only resembles the control plane is still counted.
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, httptest.NewRequest(http.MethodPost, "/v1/-/keys", nil))
	if rr.Code != http.StatusServiceUnavailable {
		t.Errorf("POST /v1/-/keys on a saturated gate = %d, want 503", rr.Code)
	}

	close(release)
	if code := <-done; code != http.StatusOK {
		t.Fatalf("slot holder status = %d, want 200", code)
	}
}

func TestInFlightLimitDoesNotCountExemptSessions(t *testing.T) {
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
	h := InFlightLimit(1, isSession)(next)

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
	gated := InFlightLimit(1, isSession)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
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

func TestKeyAuthReturns503WithRetryAfterWhenAuthStoreUnavailable(t *testing.T) {
	const rawKey = "sk-agentcc-test-valid-key"
	ks := auth.NewKeyStore(config.AuthConfig{
		Enabled: true,
		Keys: []config.AuthKeyConfig{
			{Key: rawKey, Name: "test"},
		},
	})
	ks.SetRevocationChecker(func(context.Context, string) (bool, error) {
		return false, errors.New("redis circuit breaker open")
	})

	h := KeyAuth(ks, true)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	req.Header.Set("Authorization", "Bearer "+rawKey)
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)

	if rr.Code != http.StatusServiceUnavailable {
		t.Fatalf("status = %d, want 503 (never 401 for valid key during store outage); body=%s", rr.Code, rr.Body.String())
	}
	if got := rr.Header().Get("Retry-After"); got != "1" {
		t.Fatalf("Retry-After = %q, want 1", got)
	}
	if !strings.Contains(rr.Body.String(), "auth_store_unavailable") {
		t.Fatalf("body = %s, want auth_store_unavailable", rr.Body.String())
	}
}
