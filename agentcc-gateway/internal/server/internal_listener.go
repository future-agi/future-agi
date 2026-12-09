package server

import (
	"context"
	"errors"
	"net"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
)

// configureInternalListener uses the same route tree, deadlines and size limits
// as the main server. Only this handler supplies the private listener marker.
// Security.AdminListenAddr is a parsed/validated field at the pinned baseline;
// no separate admin listener is started there. Admin paths on the main tree
// therefore pass the same service-credential refusal as every public path.
func (s *Server) configureInternalListener(handler http.Handler) {
	addr := s.cfg.Security.InternalListenAddr
	if addr == "" || s.internalInitErr != nil {
		return
	}
	s.internalServer = &http.Server{
		Addr:              addr,
		Handler:           middleware.InternalServiceListener(handler),
		ReadHeaderTimeout: s.cfg.Server.ReadHeaderTimeout,
		ReadTimeout:       s.cfg.Server.ReadTimeout,
		WriteTimeout:      s.cfg.Server.WriteTimeout,
		IdleTimeout:       s.cfg.Server.IdleTimeout,
		MaxHeaderBytes:    s.cfg.Server.MaxHeaderBytes,
	}
}

// Bind both sockets before serving either: a bad internal bind must never leave
// a seemingly healthy partial startup. A serving failure closes its sibling;
// graceful shutdown waits for both listeners without aborting in-flight calls.
func (s *Server) serveListeners() error {
	if s.internalServer == nil {
		return s.httpServer.ListenAndServe()
	}
	mainListener, err := net.Listen("tcp", s.httpServer.Addr)
	if err != nil {
		return err
	}
	defer mainListener.Close()
	internalListener, err := net.Listen("tcp", s.internalServer.Addr)
	if err != nil {
		return err
	}
	defer internalListener.Close()

	results := make(chan error, 2)
	go func() { results <- s.httpServer.Serve(mainListener) }()
	go func() { results <- s.internalServer.Serve(internalListener) }()
	first := <-results
	if first != nil && !errors.Is(first, http.ErrServerClosed) {
		_ = s.httpServer.Close()
		_ = s.internalServer.Close()
	}
	second := <-results
	if first != nil && !errors.Is(first, http.ErrServerClosed) {
		return first
	}
	return second
}

func (s *Server) shutdownListeners(ctx context.Context) error {
	if s.internalServer == nil {
		return s.httpServer.Shutdown(ctx)
	}
	results := make(chan error, 2)
	go func() { results <- s.internalServer.Shutdown(ctx) }()
	go func() { results <- s.httpServer.Shutdown(ctx) }()
	first, second := <-results, <-results
	return errors.Join(first, second)
}
