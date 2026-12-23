package middleware

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
)

func reqWithIdentity(method, path string, id auth.Identity) *http.Request {
	r := httptest.NewRequest(method, path, nil)
	ctx := context.WithValue(r.Context(), keyIdentityContextKey{}, id)
	return r.WithContext(ctx)
}

func TestMaxInFlightPerOrgIsolatesOrganizations(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/hold" {
			close(started)
			<-release
		}
		w.WriteHeader(http.StatusOK)
	})

	h := MaxInFlightPerOrg(1)(next)

	done := make(chan int, 1)
	go func() {
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, reqWithIdentity(http.MethodPost, "/v1/hold", auth.Identity{KeyID: "k-a", OrgID: "org-a"}))
		done <- rr.Code
	}()

	select {
	case <-started:
	case <-time.After(2 * time.Second):
		t.Fatal("org-a request never reached handler")
	}

	// Second concurrent request from org-a is shed with 503 org_overloaded.
	rrA := httptest.NewRecorder()
	h.ServeHTTP(rrA, reqWithIdentity(http.MethodPost, "/v1/chat/completions", auth.Identity{KeyID: "k-a2", OrgID: "org-a"}))
	if rrA.Code != http.StatusServiceUnavailable || !strings.Contains(rrA.Body.String(), "org_overloaded") {
		t.Fatalf("second org-a request = %d %s, want 503 org_overloaded", rrA.Code, rrA.Body.String())
	}
	if got := rrA.Header().Get("Retry-After"); got != "1" {
		t.Fatalf("Retry-After = %q, want 1", got)
	}

	// A request from org-b succeeds while org-a is at its cap.
	rrB := httptest.NewRecorder()
	h.ServeHTTP(rrB, reqWithIdentity(http.MethodPost, "/v1/chat/completions", auth.Identity{KeyID: "k-b", OrgID: "org-b"}))
	if rrB.Code != http.StatusOK {
		t.Fatalf("org-b request = %d %s, want 200", rrB.Code, rrB.Body.String())
	}

	// Health probes and control-plane routes are never shed.
	rrHealth := httptest.NewRecorder()
	h.ServeHTTP(rrHealth, reqWithIdentity(http.MethodGet, "/healthz", auth.Identity{KeyID: "k-a", OrgID: "org-a"}))
	if rrHealth.Code != http.StatusOK {
		t.Fatalf("healthz = %d, want 200", rrHealth.Code)
	}

	close(release)
	if code := <-done; code != http.StatusOK {
		t.Fatalf("org-a held request = %d, want 200", code)
	}

	// Once org-a finishes, its slot is released and a new request succeeds.
	rrAfter := httptest.NewRecorder()
	h.ServeHTTP(rrAfter, reqWithIdentity(http.MethodPost, "/v1/chat/completions", auth.Identity{KeyID: "k-a", OrgID: "org-a"}))
	if rrAfter.Code != http.StatusOK {
		t.Fatalf("org-a after release = %d %s, want 200", rrAfter.Code, rrAfter.Body.String())
	}
}

func TestMaxInFlightPerOrgCapsOrglessKeysByKeyID(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/hold" {
			close(started)
			<-release
		}
		w.WriteHeader(http.StatusOK)
	})

	h := MaxInFlightPerOrg(1)(next)
	done := make(chan int, 1)
	go func() {
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, reqWithIdentity(http.MethodPost, "/v1/hold", auth.Identity{KeyID: "key-1"}))
		done <- rr.Code
	}()
	<-started

	rrSame := httptest.NewRecorder()
	h.ServeHTTP(rrSame, reqWithIdentity(http.MethodPost, "/v1/chat/completions", auth.Identity{KeyID: "key-1"}))
	if rrSame.Code != http.StatusServiceUnavailable {
		t.Fatalf("same orgless key = %d, want 503", rrSame.Code)
	}

	rrOther := httptest.NewRecorder()
	h.ServeHTTP(rrOther, reqWithIdentity(http.MethodPost, "/v1/chat/completions", auth.Identity{KeyID: "key-2"}))
	if rrOther.Code != http.StatusOK {
		t.Fatalf("other orgless key = %d, want 200", rrOther.Code)
	}

	close(release)
	<-done
}
