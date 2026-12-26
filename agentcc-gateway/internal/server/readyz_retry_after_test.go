package server

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// OME-1643: once the early listener hands over, /readyz keeps answering a
// starting gateway the way the early listener did: 503 with Retry-After, so a
// caller (and the Standalone start-up check) can tell starting from failed.
// A ready answer carries no Retry-After.
func TestReadyz_NotReadyAnswersCarryRetryAfter(t *testing.T) {
	get := func(t *testing.T, h http.HandlerFunc) *httptest.ResponseRecorder {
		t.Helper()
		w := httptest.NewRecorder()
		h(w, httptest.NewRequest(http.MethodGet, "/readyz", nil))
		return w
	}
	assertNotReady := func(t *testing.T, w *httptest.ResponseRecorder) {
		t.Helper()
		if w.Code != http.StatusServiceUnavailable {
			t.Fatalf("/readyz = %d, want 503 (body=%q)", w.Code, w.Body.String())
		}
		if got := w.Header().Get("Retry-After"); got != "1" {
			t.Fatalf("/readyz 503 Retry-After = %q, want \"1\" (body=%q)", got, w.Body.String())
		}
	}

	t.Run("before Start and during shutdown", func(t *testing.T) {
		s := &Server{}
		assertNotReady(t, get(t, s.readyHandler))
	})

	t.Run("account pool vault unavailable", func(t *testing.T) {
		s := &Server{accountPoolInitErr: errors.New("vault key missing")}
		s.ready.Store(true)
		assertNotReady(t, get(t, s.readyHandler))
	})

	t.Run("waiting for the first key sync, then ready", func(t *testing.T) {
		cfg := config.DefaultConfig()
		cfg.ControlPlane = config.ControlPlaneConfig{URL: "http://app.invalid", SyncOnStartup: true}
		registry, err := providers.NewRegistry(cfg)
		if err != nil {
			t.Fatal(err)
		}
		ks := auth.NewKeyStore(cfg.Auth)
		srv := New(cfg, "", registry, pipeline.NewEngine(), ks, nil, nil, nil, testModelDBPtr(), nil, nil)
		readyEpoch733(srv)
		srv.ready.Store(true) // Start has run

		assertNotReady(t, get(t, srv.httpServer.Handler.ServeHTTP))

		ks.SyncFromHashes([]auth.SyncedKey{{ID: "key-1", KeyHash: auth.HashKey("sk-synced-1")}})
		w := get(t, srv.httpServer.Handler.ServeHTTP)
		if w.Code != http.StatusOK {
			t.Fatalf("/readyz once a key list loaded = %d, want 200 (body=%q)", w.Code, w.Body.String())
		}
		if got := w.Header().Get("Retry-After"); got != "" {
			t.Fatalf("ready /readyz Retry-After = %q, want none", got)
		}
	})
}
