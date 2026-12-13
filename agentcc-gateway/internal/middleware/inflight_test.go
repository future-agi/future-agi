package middleware

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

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
	h := InFlightLimit(1)(next)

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
