package server

import (
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"net"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// tls12CipherSuites are the TLS 1.2 suites the gateway offers: ECDHE key
// exchange with an AEAD cipher only. TLS 1.3 suites are Go's own.
var tls12CipherSuites = []uint16{
	tls.TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256,
	tls.TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256,
	tls.TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384,
	tls.TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384,
	tls.TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305_SHA256,
	tls.TLS_ECDHE_RSA_WITH_CHACHA20_POLY1305_SHA256,
}

func serverTLSConfig(minVersion uint16, getCertificate func(*tls.ClientHelloInfo) (*tls.Certificate, error)) *tls.Config {
	return &tls.Config{
		MinVersion:     minVersion,
		CipherSuites:   tls12CipherSuites,
		GetCertificate: getCertificate,
	}
}

type gatewayListener struct {
	name  string
	ln    net.Listener
	serve func(net.Listener) error
	close func() error
}

// configureInternalListener uses the same route tree, deadlines and size limits
// as the main server. Only this handler supplies the private listener marker.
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
		ConnContext:       answer.ToClient,
	}
}

// Bind all enabled sockets (HTTP, HTTPS, internal) before serving any: a bad
// certificate or port conflict fails startup before anything is served.
func (s *Server) serveListeners() error {
	if s.certs != nil {
		if err := s.certs.Load(); err != nil {
			return err
		}
	}
	var lns []gatewayListener
	closeAll := func() {
		for _, l := range lns {
			_ = l.ln.Close()
		}
	}
	if (s.cfg == nil || s.cfg.Server.HTTPOn()) && s.httpServer != nil {
		if s.earlyHTTP != nil {
			s.earlyHTTP.Attach(s.httpServer.Handler)
			s.httpServer = s.earlyHTTP.srv
			lns = append(lns, gatewayListener{
				"http",
				s.earlyHTTP.ln,
				func(net.Listener) error { return <-s.earlyHTTP.done },
				s.earlyHTTP.srv.Close,
			})
		} else {
			ln, err := net.Listen("tcp", s.httpServer.Addr)
			if err != nil {
				return fmt.Errorf("server: listening on %s: %w", s.httpServer.Addr, err)
			}
			lns = append(lns, gatewayListener{"http", ln, s.httpServer.Serve, s.httpServer.Close})
		}
	}
	if s.httpsServer != nil {
		ln, err := net.Listen("tcp", s.httpsServer.Addr)
		if err != nil {
			closeAll()
			return fmt.Errorf("server.tls: listening on %s: %w", s.httpsServer.Addr, err)
		}
		lns = append(lns, gatewayListener{"https", ln, func(ln net.Listener) error {
			return s.httpsServer.ServeTLS(endStoppedHTTP2Clients(s.httpsServer, ln, http2ClientPause), "", "")
		}, s.httpsServer.Close})
	}
	if s.internalServer != nil {
		ln, err := net.Listen("tcp", s.internalServer.Addr)
		if err != nil {
			closeAll()
			return fmt.Errorf("server.internal: listening on %s: %w", s.internalServer.Addr, err)
		}
		lns = append(lns, gatewayListener{"internal", ln, s.internalServer.Serve, s.internalServer.Close})
	}
	if s.adminServer != nil {
		ln, err := net.Listen("tcp", s.adminServer.Addr)
		if err != nil {
			closeAll()
			return fmt.Errorf("admin: listening on %s: %w", s.adminServer.Addr, err)
		}
		lns = append(lns, gatewayListener{"admin", ln, s.adminServer.Serve, s.adminServer.Close})
	}
	if len(lns) == 0 {
		return fmt.Errorf("server: no listener is on")
	}

	s.lifecycle.Lock()
	if s.shuttingDown {
		s.lifecycle.Unlock()
		closeAll()
		return nil
	}
	s.listenAddrs = make(map[string]string, len(lns))
	for _, l := range lns {
		s.listenAddrs[l.name] = l.ln.Addr().String()
	}
	if s.certs != nil {
		ctx, cancel := context.WithCancel(context.Background())
		s.stopCertReload = cancel
		go s.certs.Run(ctx)
	}
	s.startCleaningResponses()
	s.lifecycle.Unlock()

	results := make(chan error, len(lns))
	for _, l := range lns {
		l := l
		go func() { results <- l.serve(l.ln) }()
	}
	first := <-results
	if first != nil && !errors.Is(first, http.ErrServerClosed) {
		for _, l := range lns {
			_ = l.close()
		}
	}
	for i := 1; i < len(lns); i++ {
		<-results
	}
	return first
}

func (s *Server) shutdownListeners(ctx context.Context) error {
	s.lifecycle.Lock()
	s.shuttingDown = true
	stopCertReload := s.stopCertReload
	s.lifecycle.Unlock()
	if stopCertReload != nil {
		stopCertReload()
	}

	var servers []*http.Server
	if s.httpServer != nil && s.cfg.Server.HTTPOn() {
		servers = append(servers, s.httpServer)
	}
	if s.httpsServer != nil {
		servers = append(servers, s.httpsServer)
	}
	if s.internalServer != nil {
		servers = append(servers, s.internalServer)
	}
	if s.adminServer != nil {
		servers = append(servers, s.adminServer)
	}
	if len(servers) == 0 {
		return nil
	}
	type shutdownResult struct {
		srv *http.Server
		err error
	}
	results := make(chan shutdownResult, len(servers))
	for _, srv := range servers {
		srv := srv
		go func() { results <- shutdownResult{srv: srv, err: srv.Shutdown(ctx)} }()
	}
	var errs []error
	var timedOut []*http.Server
	for range servers {
		res := <-results
		if res.err != nil {
			errs = append(errs, res.err)
			timedOut = append(timedOut, res.srv)
		}
	}
	// Cancel any still-running request contexts once the shutdown deadline has
	// elapsed so streaming handlers can record partial usage/cost, enqueue
	// request logs, and write a server_shutdown error event before exit.
	if s.cancelRequests != nil {
		s.cancelRequests(errServerShutdown)
	}
	// net/http does not wait for a WebSocket session. Its handler ends now, and
	// records what the session used.
	done := s.waitInFlight(s.cancelGraceTimeout())
	if len(timedOut) > 0 {
		closeCtx, cancel := context.WithTimeout(context.Background(), shutdownCloseGrace)
		defer cancel()
		for _, srv := range timedOut {
			// net/http sends a short answer only after its handler returns, so
			// a close right away would drop it.
			_ = srv.Shutdown(closeCtx)
		}
		for _, srv := range timedOut {
			_ = srv.Close()
		}
		// A handler blocked on a client that stopped reading gets its write
		// error only from the close. It still has its request to log and settle.
		if !done {
			s.waitInFlight(shutdownCloseGrace)
		}
	}
	return errors.Join(errs...)
}

const defaultShutdownCancelGrace = 5 * time.Second

// shutdownCloseGrace bounds the last step: sending the answers of the handlers
// that ended, or ending the handlers whose connections were closed.
const shutdownCloseGrace = time.Second

func (s *Server) cancelGraceTimeout() time.Duration {
	if s.shutdownCancelGrace > 0 {
		return s.shutdownCancelGrace
	}
	return defaultShutdownCancelGrace
}

func (s *Server) trackInFlight(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// An item of a batch that is stored has a stop of its own: the batch
		// processor cuts it, and Shutdown waits for that one.
		if stop := models.ServerStop(r.Context()); stop != nil && stop != s.reqBaseCtx {
			next.ServeHTTP(w, r)
			return
		}
		s.inFlightMu.Lock()
		s.inFlight++
		s.inFlightMu.Unlock()
		defer func() {
			s.inFlightMu.Lock()
			s.inFlight--
			if s.inFlight == 0 && s.inFlightZero != nil {
				close(s.inFlightZero)
				s.inFlightZero = nil
			}
			s.inFlightMu.Unlock()
		}()
		if s.reqBaseCtx != nil {
			ctx, cancel := context.WithCancelCause(r.Context())
			if s.reqBaseCtx.Err() != nil {
				cancel(context.Cause(s.reqBaseCtx))
				defer cancel(nil)
			} else {
				stop := context.AfterFunc(s.reqBaseCtx, func() {
					cancel(context.Cause(s.reqBaseCtx))
				})
				defer func() {
					stop()
					cancel(nil)
				}()
			}
			r = r.WithContext(models.WithServerStop(ctx, s.reqBaseCtx))
		}
		next.ServeHTTP(w, r)
	})
}

func (s *Server) waitInFlight(grace time.Duration) bool {
	s.inFlightMu.Lock()
	if s.inFlight == 0 {
		s.inFlightMu.Unlock()
		return true
	}
	ch := s.inFlightZero
	if ch == nil {
		ch = make(chan struct{})
		s.inFlightZero = ch
	}
	s.inFlightMu.Unlock()

	timer := time.NewTimer(grace)
	defer timer.Stop()
	select {
	case <-ch:
		return true
	case <-timer.C:
		return false
	}
}
