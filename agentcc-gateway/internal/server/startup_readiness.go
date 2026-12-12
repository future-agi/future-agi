package server

import (
	"log/slog"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

type startupReadiness struct {
	configsPending bool
	spendPending   bool
	deadline       time.Time
	timer          *time.Timer
}

func newStartupReadiness(cfg *config.Config) startupReadiness {
	// Only managed startup with global budgets holds readiness. Other modes
	// can still fetch tenant spend and refresh configs in the background.
	wait := cfg.ControlPlane.URL != "" && cfg.ControlPlane.SyncOnStartup && cfg.Budgets.Enabled
	return startupReadiness{configsPending: wait, spendPending: wait}
}

// Called with lifecycle held, after the listeners have bound.
func (s *Server) startReadinessLocked(started time.Time) {
	if s.startup.configsPending || s.startup.spendPending {
		s.startup.deadline = started.Add(5 * time.Minute)
		s.startup.timer = time.AfterFunc(time.Until(s.startup.deadline), func() { s.isReady() })
	}
	s.ready.Store(true)
}

// StartupSyncComplete releases the key/org prerequisite for readiness.
func (s *Server) StartupSyncComplete() { s.completeStartupGate(&s.startup.configsPending) }

// SpendSeedComplete releases the spend prerequisite for readiness.
func (s *Server) SpendSeedComplete() { s.completeStartupGate(&s.startup.spendPending) }

func (s *Server) completeStartupGate(pending *bool) {
	s.lifecycle.Lock()
	defer s.lifecycle.Unlock()
	// Account for the deadline even when a late completion races the timer.
	s.expireStartupWaitLocked(time.Now())
	*pending = false
	if !s.startup.configsPending && !s.startup.spendPending && s.startup.timer != nil {
		s.startup.timer.Stop()
	}
}

func (s *Server) expireStartupWaitLocked(now time.Time) {
	g := &s.startup
	if !s.ready.Load() || (!g.configsPending && !g.spendPending) || g.deadline.IsZero() || now.Before(g.deadline) {
		return
	}
	slog.Warn("ready without startup syncs", "waiting_for_configs", g.configsPending, "waiting_for_spend", g.spendPending)
	g.configsPending, g.spendPending = false, false
}

func (s *Server) isReady() bool {
	s.lifecycle.Lock()
	defer s.lifecycle.Unlock()
	s.expireStartupWaitLocked(time.Now())
	return s.ready.Load() && !s.startup.configsPending && !s.startup.spendPending
}
