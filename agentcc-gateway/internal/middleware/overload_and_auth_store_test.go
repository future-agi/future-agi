package middleware

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestKeyAuth_RevocationStoreFailureReturns503WithRetryAfter(t *testing.T) {
	ks := auth.NewKeyStore(config.AuthConfig{
		Keys: []config.AuthKeyConfig{{Key: "sk-valid-key-503", Name: "valid"}},
	})
	ks.SetRevocationChecker(func(ctx context.Context, key *auth.APIKey) (bool, error) {
		return false, errors.New("redis timeout")
	})

	h := KeyAuth(ks, true, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	req.Header.Set("Authorization", "Bearer sk-valid-key-503")
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)

	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status = %d, want 503 (never false 401 on revocation store outage)", rec.Code)
	}
	if rec.Header().Get("Retry-After") == "" {
		t.Fatal("expected Retry-After header on 503 auth_store_unavailable")
	}
}

func TestMaxInFlight_ShedsBeforeAuthWith503AndRetryAfter(t *testing.T) {
	var authCalls atomic.Int64
	ks := auth.NewKeyStore(config.AuthConfig{
		Keys: []config.AuthKeyConfig{{Key: "sk-valid-overload", Name: "valid"}},
	})
	ks.SetRevocationChecker(func(ctx context.Context, key *auth.APIKey) (bool, error) {
		authCalls.Add(1)
		return false, nil
	})

	gate := make(chan struct{})
	inHandler := make(chan struct{}, 2)

	var handler http.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/healthz" {
			w.WriteHeader(http.StatusOK)
			return
		}
		inHandler <- struct{}{}
		<-gate
		w.WriteHeader(http.StatusOK)
	})
	handler = KeyAuth(ks, true, nil)(handler)
	handler = MaxInFlight(2)(handler)

	var wg sync.WaitGroup
	for range 2 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
			req.Header.Set("Authorization", "Bearer sk-valid-overload")
			rec := httptest.NewRecorder()
			handler.ServeHTTP(rec, req)
			if rec.Code != http.StatusOK {
				t.Errorf("admitted request status = %d, want 200", rec.Code)
			}
		}()
	}

	<-inHandler
	<-inHandler

	// 3rd concurrent request must be shed BEFORE KeyAuth runs.
	shedReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	shedReq.Header.Set("Authorization", "Bearer sk-valid-overload")
	shedRec := httptest.NewRecorder()
	handler.ServeHTTP(shedRec, shedReq)

	if shedRec.Code != http.StatusServiceUnavailable {
		t.Fatalf("shed status = %d, want 503", shedRec.Code)
	}
	if shedRec.Header().Get("Retry-After") != "1" {
		t.Fatalf("Retry-After = %q, want 1", shedRec.Header().Get("Retry-After"))
	}
	if authCalls.Load() != 2 {
		t.Fatalf("authCalls = %d, want 2 (shed request must not touch auth store)", authCalls.Load())
	}

	// Health probe must still pass under overload.
	healthReq := httptest.NewRequest(http.MethodGet, "/healthz", nil)
	healthRec := httptest.NewRecorder()
	handler.ServeHTTP(healthRec, healthReq)
	if healthRec.Code != http.StatusOK {
		t.Fatalf("/healthz under overload = %d, want 200", healthRec.Code)
	}

	close(gate)
	wg.Wait()
}
