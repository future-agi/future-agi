package alerting

import (
	"context"
	"errors"
	"log/slog"
	"runtime/debug"
	"sync"
	"time"

	alertpkg "github.com/futureagi/agentcc-gateway/internal/alerting"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// SharedInterval is how often a gateway reports to the counts that all gateways
// share.
const SharedInterval = 5 * time.Second

// leaveTimeout bounds the last report of a gateway that stops.
const leaveTimeout = 2 * time.Second

// sharedCounts is the timer of WatchShared.
type sharedCounts struct {
	counts *redisstate.AlertCounts
	stop   func()
	ended  chan struct{}

	mu      sync.Mutex // held for a whole report
	noCheck bool
	failing bool
}

// WatchShared makes all gateways on one Redis count together for the rules for too
// little traffic. Each gateway reports what it counted, and one of them sends the
// alert when a rule comes true. While Redis cannot be reached these rules are
// silent, and the counts wait for it. Call it once, before the first request, and
// not with WatchQuiet.
func (p *Plugin) WatchShared(counts *redisstate.AlertCounts) {
	stop := make(chan struct{})
	s := &sharedCounts{counts: counts, stop: sync.OnceFunc(func() { close(stop) }), ended: make(chan struct{})}
	p.shared = s
	if p.manager != nil {
		p.manager.ShareCounts()
	}
	go func() {
		defer close(s.ended)
		ticker := time.NewTicker(counts.Interval())
		defer ticker.Stop()
		for {
			select {
			case <-stop:
				return
			case <-ticker.C:
				p.reportShared(context.Background(), false)
			}
		}
	}()
}

// WatchesShared reports whether the timer of WatchShared runs.
func (p *Plugin) WatchesShared() bool { return p.shared != nil && running(p.shared.ended) }

// stopSharedChecks waits for a running check. The gateway reports on until
// leaveShared: its last requests are still ending.
func (p *Plugin) stopSharedChecks() {
	if s := p.shared; s != nil {
		s.mu.Lock()
		defer s.mu.Unlock()
		s.noCheck = true
	}
}

// leaveShared reports what is left and that this gateway is gone, so that the
// others do not wait for it.
func (p *Plugin) leaveShared(ctx context.Context) {
	if p.shared == nil {
		return
	}
	p.shared.stop()
	<-p.shared.ended
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), leaveTimeout)
	defer cancel()
	p.reportShared(ctx, true)
}

// reportShared reports the rules for too little traffic of the operator and of
// every org, also of one that sent no request yet.
func (p *Plugin) reportShared(ctx context.Context, leaving bool) {
	s := p.shared
	s.mu.Lock()
	defer s.mu.Unlock()
	defer func() {
		if r := recover(); r != nil {
			slog.Error("alert check panicked", "panic", r, "stack", string(debug.Stack()))
		}
	}()
	var failed error
	report := func(owner string, m *alertpkg.Manager) {
		rep := alertpkg.SharedReport{Owner: owner, Active: p.inProgress.takeSeen(owner), Check: !s.noCheck, Leaving: leaving}
		if err := p.sender.ReportShared(ctx, s.counts, m, rep); err != nil {
			if rep.Active {
				p.inProgress.putSeen(owner)
			}
			failed = errors.Join(failed, err)
		}
	}
	if p.enabled && p.manager != nil {
		report("", p.manager)
	}
	if p.tenantStore != nil {
		for orgID := range p.tenantStore.GetAll() {
			// Read again: a save since the list was made has its own rules.
			cfg := p.tenantStore.Get(orgID)
			switch {
			case cfg == nil:
			case hasQuietRule(cfg.Alerting):
				report(orgID, p.getOrgManager(orgID, cfg.Alerting))
			case cfg.Alerting == nil || !cfg.Alerting.Enabled:
				// Another gateway may get the requests of this time, which
				// nobody counts.
				p.dropCounts(orgID)
			}
		}
	}
	if (failed != nil) != s.failing {
		s.failing = failed != nil
		if s.failing {
			slog.Warn("alert rules for too little traffic are not checked until Redis answers", "error", failed)
		} else {
			slog.Info("alert rules for too little traffic are checked again")
		}
	}
}
