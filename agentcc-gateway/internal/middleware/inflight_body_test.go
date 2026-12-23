package middleware

import (
	"bytes"
	"context"
	"errors"
	"io"
	"math"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
)

func withOrgIdentity(r *http.Request, orgID string) *http.Request {
	return r.WithContext(context.WithValue(r.Context(), keyIdentityContextKey{}, auth.Identity{OrgID: orgID}))
}

func TestMaxInFlightBodyBytesPerOrgIsolation(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})

	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Hold") == "1" {
			close(started)
			<-release
		}
		w.WriteHeader(http.StatusOK)
	})

	// Total 200 bytes, per-org 100 bytes.
	h := MaxInFlightBodyBytes(200, 100)(next)

	// Hold an 80-byte request for org-a.
	done := make(chan int, 1)
	go func() {
		req := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 80))), "org-a")
		req.Header.Set("X-Hold", "1")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		done <- rec.Code
	}()
	<-started

	// Second 50-byte request from org-a pushes org-a to 130 > 100 -> 503.
	reqA2 := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 50))), "org-a")
	recA2 := httptest.NewRecorder()
	h.ServeHTTP(recA2, reqA2)
	if recA2.Code != http.StatusServiceUnavailable {
		t.Fatalf("second org-a request status = %d, want 503", recA2.Code)
	}
	if recA2.Header().Get("Retry-After") != "1" {
		t.Fatalf("Retry-After = %q, want %q", recA2.Header().Get("Retry-After"), "1")
	}

	// Meanwhile, an 80-byte request from org-b stays within org-b (80 <= 100) and total (160 <= 200) -> 200.
	reqB := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 80))), "org-b")
	recB := httptest.NewRecorder()
	h.ServeHTTP(recB, reqB)
	if recB.Code != http.StatusOK {
		t.Fatalf("org-b request status = %d, want 200", recB.Code)
	}

	// Release held org-a request and verify org-a's budget is freed.
	close(release)
	if code := <-done; code != http.StatusOK {
		t.Fatalf("held org-a request status = %d, want 200", code)
	}

	reqA3 := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 80))), "org-a")
	recA3 := httptest.NewRecorder()
	h.ServeHTTP(recA3, reqA3)
	if recA3.Code != http.StatusOK {
		t.Fatalf("org-a request after release status = %d, want 200", recA3.Code)
	}
}

func TestMaxInFlightBodyBytesTotalCap(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})

	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Hold") == "1" {
			close(started)
			<-release
		}
		w.WriteHeader(http.StatusOK)
	})

	// Total 120 bytes, per-org 100 bytes.
	h := MaxInFlightBodyBytes(120, 100)(next)

	done := make(chan int, 1)
	go func() {
		req := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 80))), "org-a")
		req.Header.Set("X-Hold", "1")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		done <- rec.Code
	}()
	<-started

	// org-b's 60-byte request fits org-b (60 <= 100) but exceeds total (140 > 120) -> 503.
	reqB := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 60))), "org-b")
	recB := httptest.NewRecorder()
	h.ServeHTTP(recB, reqB)
	if recB.Code != http.StatusServiceUnavailable {
		t.Fatalf("org-b request over total cap status = %d, want 503", recB.Code)
	}

	close(release)
	if code := <-done; code != http.StatusOK {
		t.Fatalf("held request status = %d, want 200", code)
	}
}

func TestMaxInFlightBodyBytesChunkedBodyAndRelease(t *testing.T) {
	var readErr error
	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, readErr = io.ReadAll(r.Body)
		if errors.Is(readErr, ErrInFlightBodyBudgetExceeded) {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusOK)
	})

	// Per-org cap 64 bytes, total 128 bytes.
	h := MaxInFlightBodyBytes(128, 64)(next)

	// Chunked request (ContentLength = -1) with 100 bytes exceeds 64-byte per-org cap.
	reqOver := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 100))), "org-a")
	reqOver.ContentLength = -1
	recOver := httptest.NewRecorder()
	h.ServeHTTP(recOver, reqOver)
	if !errors.Is(readErr, ErrInFlightBodyBudgetExceeded) {
		t.Fatalf("chunked read error = %v, want ErrInFlightBodyBudgetExceeded", readErr)
	}
	if recOver.Code != http.StatusServiceUnavailable {
		t.Fatalf("chunked over-cap status = %d, want 503", recOver.Code)
	}

	// Budget charged before hitting the cap must have been released on return.
	readErr = nil
	reqOK := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 50))), "org-a")
	reqOK.ContentLength = -1
	recOK := httptest.NewRecorder()
	h.ServeHTTP(recOK, reqOK)
	if readErr != nil {
		t.Fatalf("subsequent chunked read error = %v, want nil", readErr)
	}
	if recOK.Code != http.StatusOK {
		t.Fatalf("subsequent chunked status = %d, want 200", recOK.Code)
	}
}

func TestMaxInFlightBodyBytesExemptsControlPlaneAndHealth(t *testing.T) {
	next := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	})

	// Tiny 1-byte limit: every counted request with >1 byte would be shed.
	h := MaxInFlightBodyBytes(1, 1, func(r *http.Request) bool {
		return r.URL.Path == "/v1/exempt"
	})(next)

	for _, path := range []string{"/healthz", "/readyz", "/livez", "/-/orgs/org-a/config", "/v1/exempt"} {
		req := withOrgIdentity(httptest.NewRequest(http.MethodPost, path, bytes.NewReader(make([]byte, 64))), "org-a")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Errorf("%s: status = %d, want 200", path, rec.Code)
		}
	}
}

func TestMaxInFlightBodyBytesOverflowSafeAndKeyFallback(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})

	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Hold") == "1" {
			close(started)
			<-release
		}
		w.WriteHeader(http.StatusOK)
	})

	h := MaxInFlightBodyBytes(200, 100)(next)

	// Hold an 80-byte request for an org-less key (falls back to key:<KeyID>).
	done := make(chan int, 1)
	go func() {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 80)))
		req = req.WithContext(context.WithValue(req.Context(), keyIdentityContextKey{}, auth.Identity{KeyID: "key-1"}))
		req.Header.Set("X-Hold", "1")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		done <- rec.Code
	}()
	<-started

	// A request with ContentLength = math.MaxInt64 must be refused without int64 overflow.
	reqMax := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", http.NoBody)
	reqMax = reqMax.WithContext(context.WithValue(reqMax.Context(), keyIdentityContextKey{}, auth.Identity{KeyID: "key-1"}))
	reqMax.ContentLength = math.MaxInt64
	recMax := httptest.NewRecorder()
	h.ServeHTTP(recMax, reqMax)
	if recMax.Code != http.StatusServiceUnavailable {
		t.Fatalf("math.MaxInt64 ContentLength status = %d, want 503", recMax.Code)
	}

	// Live accounting for key-1 must remain intact (80 + 50 > 100 -> 503).
	reqKey2 := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(make([]byte, 50)))
	reqKey2 = reqKey2.WithContext(context.WithValue(reqKey2.Context(), keyIdentityContextKey{}, auth.Identity{KeyID: "key-1"}))
	recKey2 := httptest.NewRecorder()
	h.ServeHTTP(recKey2, reqKey2)
	if recKey2.Code != http.StatusServiceUnavailable {
		t.Fatalf("second org-less key request status = %d, want 503", recKey2.Code)
	}

	close(release)
	if code := <-done; code != http.StatusOK {
		t.Fatalf("held request status = %d, want 200", code)
	}
}
