package server

import (
	"context"
	"fmt"
	"net"
	"net/http"
	"sync"
	"sync/atomic"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

// EarlyHTTPListener binds the gateway HTTP socket before slow startup steps
// (such as loading the connector catalog in initConnectors) complete, answering
// 503 Service Unavailable + Retry-After: 1 instead of resetting connections,
// then atomically hands off the live socket to the wired Server handler.
type EarlyHTTPListener struct {
	ln        net.Listener
	srv       *http.Server
	ready     atomic.Pointer[http.Handler]
	done      chan error
	closeOnce sync.Once
}

// StartEarlyHTTPListener opens the HTTP listener for cfg.Addr() and begins
// answering requests with 503 + Retry-After until Attach swaps in the real
// gateway handler.
func StartEarlyHTTPListener(cfg *config.Config) (*EarlyHTTPListener, error) {
	if cfg == nil || !cfg.Server.HTTPOn() {
		return nil, nil
	}
	addr := cfg.Addr()
	if addr == "" {
		return nil, nil
	}
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return nil, fmt.Errorf("server: listening on %s: %w", addr, err)
	}
	e := &EarlyHTTPListener{
		ln:   ln,
		done: make(chan error, 1),
	}
	e.srv = &http.Server{
		Addr:              addr,
		Handler:           http.HandlerFunc(e.serveHTTP),
		ReadHeaderTimeout: cfg.Server.ReadHeaderTimeout,
		ReadTimeout:       cfg.Server.ReadTimeout,
		WriteTimeout:      cfg.Server.WriteTimeout,
		IdleTimeout:       cfg.Server.IdleTimeout,
		MaxHeaderBytes:    cfg.Server.MaxHeaderBytes,
		ConnContext:       answer.ToClient,
	}
	go func() {
		e.done <- e.srv.Serve(ln)
	}()
	return e, nil
}

func (e *EarlyHTTPListener) serveHTTP(w http.ResponseWriter, r *http.Request) {
	if h := e.ready.Load(); h != nil {
		(*h).ServeHTTP(w, r)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	switch r.URL.Path {
	case "/healthz", "/livez":
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"status":"ok"}`))
	case "/readyz":
		w.Header().Set("Retry-After", "1")
		w.WriteHeader(http.StatusServiceUnavailable)
		_, _ = w.Write([]byte(`{"status":"not_ready","reason":"connector_catalog_loading"}`))
	default:
		w.Header().Set("Retry-After", "1")
		w.WriteHeader(http.StatusServiceUnavailable)
		_, _ = w.Write([]byte(`{"error":{"message":"gateway is starting; connector catalog is loading","type":"server_error","code":"gateway_starting"}}`))
	}
}

// Addr returns the bound TCP address (useful when bound to port 0 in tests).
func (e *EarlyHTTPListener) Addr() string {
	if e == nil || e.ln == nil {
		return ""
	}
	return e.ln.Addr().String()
}

// Attach atomically promotes the early listener to serve handler.
func (e *EarlyHTTPListener) Attach(handler http.Handler) {
	if e == nil || handler == nil {
		return
	}
	e.ready.Store(&handler)
}

// Close closes the early listener (used if startup fails before Server.Start).
func (e *EarlyHTTPListener) Close() error {
	if e == nil {
		return nil
	}
	var err error
	e.closeOnce.Do(func() {
		err = e.srv.Close()
	})
	return err
}

// Shutdown gracefully drains the early listener.
func (e *EarlyHTTPListener) Shutdown(ctx context.Context) error {
	if e == nil {
		return nil
	}
	return e.srv.Shutdown(ctx)
}

// SetEarlyHTTPListener attaches a pre-bound EarlyHTTPListener to Server so
// Start promotes the already-open HTTP socket without re-binding.
func (s *Server) SetEarlyHTTPListener(e *EarlyHTTPListener) {
	if s == nil || e == nil {
		return
	}
	s.earlyHTTP = e
}
