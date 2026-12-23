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

	h := MaxInFlightPerOrg(1, 0, true)(next)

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

	h := MaxInFlightPerOrg(1, 0, true)(next)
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

// A tenant alone has every slot. Once the gateway is full, it gets no more, and
// each other tenant still gets its share.
func TestMaxInFlightPerOrgAppliesOnlyWhenFull(t *testing.T) {
	const maxInFlight, share = 8, 2
	release := make(chan struct{})
	entered := make(chan struct{}, 2*maxInFlight)
	h := MaxInFlightPerOrg(share, maxInFlight, false)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		entered <- struct{}{}
		<-release
		w.WriteHeader(http.StatusOK)
	}))
	codes := make(chan int, 2*maxInFlight)
	hold := func(id auth.Identity) {
		t.Helper()
		go func() {
			rr := httptest.NewRecorder()
			h.ServeHTTP(rr, reqWithIdentity(http.MethodPost, "/v1/chat/completions", id))
			codes <- rr.Code
		}()
		select {
		case <-entered:
		case code := <-codes:
			t.Fatalf("%+v refused with %d, want a slot", id, code)
		case <-time.After(2 * time.Second):
			t.Fatalf("%+v never reached the handler", id)
		}
	}
	refused := func(id auth.Identity) {
		t.Helper()
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, reqWithIdentity(http.MethodPost, "/v1/chat/completions", id))
		if rr.Code != http.StatusServiceUnavailable || !strings.Contains(rr.Body.String(), "org_overloaded") {
			t.Fatalf("%+v = %d %s, want 503 org_overloaded", id, rr.Code, rr.Body.String())
		}
	}

	orgA := auth.Identity{KeyID: "k-a", OrgID: "org-a"}
	for range maxInFlight {
		hold(orgA)
	}
	refused(orgA)
	// The last one has no identity, as when auth is off.
	others := []auth.Identity{{KeyID: "k-b", OrgID: "org-b"}, {KeyID: "k-internal", Internal: true}, {}}
	for _, id := range others {
		for range share {
			hold(id)
		}
		refused(id)
	}
	close(release)
	for range maxInFlight + share*len(others) {
		if code := <-codes; code != http.StatusOK {
			t.Fatalf("held request = %d, want 200", code)
		}
	}
}

// A configured cap holds on a gateway with room, but not for the platform's own
// key: the calls of all customers share it.
func TestMaxInFlightPerOrgHardCapSkipsTheInternalKey(t *testing.T) {
	const maxInFlight, share = 8, 2
	for _, tc := range []struct {
		name string
		id   auth.Identity
		want int
	}{
		{"organization", auth.Identity{KeyID: "k-a", OrgID: "org-a"}, share},
		{"customer key without an organization", auth.Identity{KeyID: "k-orgless"}, share},
		{"internal key of an organization", auth.Identity{KeyID: "k-i", OrgID: "org-a", Internal: true}, share},
		{"internal key without an organization", auth.Identity{KeyID: "k-i", Internal: true}, maxInFlight},
		{"no identity", auth.Identity{}, maxInFlight},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var served int
			var h http.Handler
			// Each admitted request sends the next one while it holds its slot.
			h = MaxInFlightPerOrg(share, maxInFlight, true)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				served++
				if served < 2*maxInFlight {
					h.ServeHTTP(httptest.NewRecorder(), r)
				}
				w.WriteHeader(http.StatusOK)
			}))
			h.ServeHTTP(httptest.NewRecorder(), reqWithIdentity(http.MethodPost, "/v1/chat/completions", tc.id))
			if served != tc.want {
				t.Fatalf("%d parallel requests served, want %d", served, tc.want)
			}
		})
	}
}
