package server

import (
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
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
			return s.httpsServer.ServeTLS(ln, "", "")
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
	results := make(chan error, len(servers))
	for _, srv := range servers {
		srv := srv
		go func() { results <- srv.Shutdown(ctx) }()
	}
	var errs []error
	for range servers {
		errs = append(errs, <-results)
	}
	// net/http does not wait for a WebSocket session. The handler of a voice
	// session ends now, and records what the session used.
	if s.endVoiceSessions != nil {
		s.endVoiceSessions()
	}
	s.waitVoiceSessions(s.cancelGraceTimeout())
	return errors.Join(errs...)
}

const defaultShutdownCancelGrace = 5 * time.Second

func (s *Server) cancelGraceTimeout() time.Duration {
	if s.shutdownCancelGrace > 0 {
		return s.shutdownCancelGrace
	}
	return defaultShutdownCancelGrace
}

// serverStopKey holds the context that ends when the gateway stops, for a
// handler that goes on after the time limit of its request: the request's own
// context has ended by then and cannot tell it of a stop.
type serverStopKey struct{}

func serverStop(ctx context.Context) context.Context {
	stop, _ := ctx.Value(serverStopKey{}).(context.Context)
	return stop
}

// trackVoiceSession tells next, a voice route, of a stop, and counts it from
// before its WebSocket opens until it has recorded what the session used.
func (s *Server) trackVoiceSession(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		s.voiceMu.Lock()
		s.voiceOpen++
		s.voiceMu.Unlock()
		defer func() {
			s.voiceMu.Lock()
			s.voiceOpen--
			if s.voiceOpen == 0 && s.voiceDone != nil {
				close(s.voiceDone)
				s.voiceDone = nil
			}
			s.voiceMu.Unlock()
		}()
		next(w, r.WithContext(context.WithValue(r.Context(), serverStopKey{}, s.voiceStop)))
	}
}

// waitVoiceSessions waits until no voice session is open, for at most grace.
func (s *Server) waitVoiceSessions(grace time.Duration) {
	s.voiceMu.Lock()
	if s.voiceOpen == 0 {
		s.voiceMu.Unlock()
		return
	}
	if s.voiceDone == nil {
		s.voiceDone = make(chan struct{})
	}
	done := s.voiceDone
	s.voiceMu.Unlock()

	timer := time.NewTimer(grace)
	defer timer.Stop()
	select {
	case <-done:
	case <-timer.C:
		slog.Warn("shutdown: voice sessions did not end in time")
	}
}
