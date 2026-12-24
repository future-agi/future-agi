package alerting

import (
	"context"
	"testing"
	"time"

	alertpkg "github.com/futureagi/agentcc-gateway/internal/alerting"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	fiveErrors = `{"name":"errors","metric":"error_count","condition":">=","threshold":5,"window":"10m"}`
	noTraffic  = `{"name":"no traffic","metric":"request_count","condition":"<","threshold":1,"window":"1s","cooldown":"1h"}`
)

func failedRequests(p *Plugin, orgID string, n int) {
	for range n {
		rc := newTestRC()
		rc.Metadata[tenant.MetadataKeyOrgID] = orgID
		rc.Metadata["auth_key_name"] = "checkout"
		rc.Errors = []error{&models.APIError{Status: 502, Message: "provider failed"}}
		p.ProcessResponse(context.Background(), rc)
	}
}

// Every push of an org's settings rebuilds its rules, whichever setting changed.
func TestRuleCountsAcrossAPushOfTheSettings(t *testing.T) {
	const filtered = `{"name":"errors","metric":"error_count","condition":">=","threshold":5,"window":"10m","filters":{"api_keys":["checkout"]}}`
	tests := []struct {
		name          string
		before, after string
		off           bool // one failure while alerting is off
		alerts        int
	}{
		{"nothing about the rule changed", fiveErrors, fiveErrors, false, 1},
		{"the same filter", filtered, filtered, false, 1},
		{"a lower threshold", `{"name":"errors","metric":"error_count","condition":">=","threshold":50,"window":"10m"}`, fiveErrors, false, 1},
		{"another window", `{"name":"errors","metric":"error_count","condition":">=","threshold":5,"window":"5m"}`, fiveErrors, false, 0},
		{"another metric", `{"name":"errors","metric":"request_count","condition":">=","threshold":5,"window":"10m"}`, fiveErrors, false, 0},
		{"another filter", fiveErrors, filtered, false, 0},
		{"alerting was off for a request", fiveErrors, fiveErrors, true, 0},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			hook := newBodyRecorder(t)
			store := tenant.NewStore()
			p := New(nil, false, store, egressGuard(t, hook.hostPort()))
			push := func(rule string, enabled bool) {
				cfg := r7OrgAlerting(t, rule, hook.srv.URL, hook.srv.URL)
				cfg.Alerting.Rules[0].Channels = []string{"hook"}
				cfg.Alerting.Enabled = enabled
				store.Set("org-a", cfg)
				p.InvalidateOrg("org-a")
			}
			push(tt.before, true)
			failedRequests(p, "org-a", 4)
			if tt.off {
				push(tt.before, false)
				failedRequests(p, "org-a", 1)
			}
			push(tt.after, true)
			failedRequests(p, "org-a", 1)
			settle(t, p)
			if got := len(hook.Bodies()); got != tt.alerts {
				t.Fatalf("4 failures, a push and 1 failure sent %d alerts, want %d", got, tt.alerts)
			}
		})
	}
}

// No request ends while traffic is stopped, also for an org that sent none yet.
func TestWatchQuietReportsStoppedTraffic(t *testing.T) {
	quiet, busy, off := newBodyRecorder(t), newBodyRecorder(t), newBodyRecorder(t)
	store := tenant.NewStore()
	store.Set("quiet", r7OrgAlerting(t, noTraffic, quiet.srv.URL, quiet.srv.URL))
	store.Set("busy", r7OrgAlerting(t, noTraffic, busy.srv.URL, busy.srv.URL))
	disabled := r7OrgAlerting(t, noTraffic, off.srv.URL, off.srv.URL)
	disabled.Alerting.Enabled = false
	store.Set("off", disabled)
	p := New(nil, false, store, egressGuard(t, quiet.hostPort(), busy.hostPort(), off.hostPort()))
	p.WatchQuiet(20 * time.Millisecond)

	started := time.Now()
	for len(quiet.Bodies()) < 2 {
		if time.Since(started) > 10*time.Second {
			t.Fatal("traffic stopped for ten windows and no alert was sent")
		}
		failedRequests(p, "busy", 1)
		time.Sleep(5 * time.Millisecond)
	}
	if waited := time.Since(started); waited < time.Second {
		t.Fatalf("alerted after %v, before a whole window was counted", waited)
	}
	settle(t, p)
	if got := len(quiet.Bodies()); got != 2 {
		t.Fatalf("the quiet org got %d alerts, want one for each channel", got)
	}
	if got := len(busy.Bodies()) + len(off.Bodies()); got != 0 {
		t.Fatalf("%d alerts for an org with traffic or with alerting off", got)
	}
}

// waitFor waits until ok, and fails the test after ten seconds.
func waitFor(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for started := time.Now(); !ok(); time.Sleep(5 * time.Millisecond) {
		if time.Since(started) > 10*time.Second {
			t.Fatal("waited ten seconds for " + what)
		}
	}
}

func operatorRule(hook *bodyRecorder) *alertpkg.Manager {
	return alertpkg.NewManager(config.AlertingConfig{
		Rules:    []config.AlertRuleConfig{{Name: "no traffic", Metric: "request_count", Condition: "<", Threshold: 1, Window: time.Second, Cooldown: time.Hour, Channels: []string{"hook"}}},
		Channels: []config.AlertChannelConfig{{Name: "hook", Type: "webhook", URL: hook.srv.URL}},
	})
}

// Without the timer (a gateway with Redis) a pause of two windows is reported by
// the request that ends it, when that begins. The rules here have a window of one
// second, and a pause sends three alerts: two channels of the org and one of the
// operator.
func TestAPauseIsReportedWithTheRequestThatEndsIt(t *testing.T) {
	type run struct {
		begin func() *models.RequestContext
		end   func(*models.RequestContext)
		alone func(took time.Duration) // one request with nothing beside it
	}
	tests := []struct {
		name   string
		steps  func(run)
		alerts int
	}{
		{"a pause of two windows", func(r run) {
			r.alone(0)
			time.Sleep(2300 * time.Millisecond)
			r.begin()
		}, 3},
		{"a pause of little more than one window", func(r run) {
			r.alone(0)
			time.Sleep(1300 * time.Millisecond)
			r.alone(0)
		}, 0},
		{"long answers with short gaps", func(r run) {
			r.alone(1500 * time.Millisecond)
			time.Sleep(900 * time.Millisecond)
			r.alone(1500 * time.Millisecond)
		}, 0},
		{"a request while a long one runs", func(r run) {
			long := r.begin()
			time.Sleep(2300 * time.Millisecond)
			r.alone(0)
			r.end(long)
		}, 0},
		{"the first request after the pause is long, and others end before it", func(r run) {
			r.alone(0)
			time.Sleep(2300 * time.Millisecond)
			long := r.begin()
			r.alone(0)
			time.Sleep(1200 * time.Millisecond)
			r.alone(0)
			r.end(long)
		}, 3},
		{"a request that was refused before the alerts saw it begin", func(r run) {
			r.alone(0)
			time.Sleep(2300 * time.Millisecond)
			r.end(newTestRC())
		}, 3},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()
			org, operator := newBodyRecorder(t), newBodyRecorder(t)
			store := tenant.NewStore()
			store.Set("org-a", r7OrgAlerting(t, noTraffic, org.srv.URL, org.srv.URL))
			p := New(operatorRule(operator), true, store, egressGuard(t, org.hostPort()))
			var r run
			r.begin = func() *models.RequestContext {
				rc := newTestRC()
				rc.Metadata[tenant.MetadataKeyOrgID] = "org-a"
				p.ProcessRequest(t.Context(), rc)
				return rc
			}
			r.end = func(rc *models.RequestContext) {
				rc.Metadata[tenant.MetadataKeyOrgID] = "org-a"
				p.ProcessResponse(t.Context(), rc)
			}
			r.alone = func(took time.Duration) {
				rc := r.begin()
				time.Sleep(took)
				r.end(rc)
			}
			tt.steps(r)
			settle(t, p)
			if got := len(org.Bodies()) + len(operator.Bodies()); got != tt.alerts {
				t.Fatalf("%d alerts, want %d", got, tt.alerts)
			}
		})
	}
}

// The context of a request can end long before the request does: the caller went
// away, or a route gives the plugins a context for one step only.
func TestARequestWhoseContextEndedIsNoPause(t *testing.T) {
	hook := newBodyRecorder(t)
	p := New(operatorRule(hook), true, nil, nil)
	ctx, cancel := context.WithCancel(t.Context())
	rc := newTestRC()
	p.ProcessRequest(ctx, rc)
	cancel()
	time.Sleep(2300 * time.Millisecond)
	p.ProcessResponse(t.Context(), rc)
	settle(t, p)
	if got := len(hook.Bodies()); got != 0 {
		t.Fatalf("%d alerts, though the request ran all the time", got)
	}
}

// A voice session goes on after the time to connect.
func TestWatchQuietWaitsForTheWholeRequest(t *testing.T) {
	hook := newBodyRecorder(t)
	p := New(operatorRule(hook), true, nil, nil)
	p.WatchQuiet(20 * time.Millisecond)
	session, endSession := context.WithCancel(t.Context())
	defer endSession()
	connect, connected := context.WithCancel(session)
	p.ProcessRequest(models.WithWholeRequest(connect, session), newTestRC())
	connected()
	time.Sleep(1300 * time.Millisecond)
	if got := len(hook.Bodies()); got != 0 {
		t.Fatalf("%d alerts while the session was open", got)
	}
	endSession()
	waitFor(t, "the alert after the session", func() bool { return len(hook.Bodies()) == 1 })
	settle(t, p)
}

func TestWatchQuietChecksTheOperatorsRules(t *testing.T) {
	hook := newBodyRecorder(t)
	p := New(operatorRule(hook), true, nil, nil)
	p.WatchQuiet(20 * time.Millisecond)
	waitFor(t, "the alert of the operator's rule", func() bool { return len(hook.Bodies()) == 1 })
	settle(t, p)
	if p.WatchesQuiet() {
		t.Fatal("the timer runs on after Close")
	}
}

// A rule counts a request when it ends. Until then it is traffic all the same.
func TestWatchQuietWaitsForARequestInProgress(t *testing.T) {
	hook, operator := newBodyRecorder(t), newBodyRecorder(t)
	store := tenant.NewStore()
	store.Set("org-a", r7OrgAlerting(t, noTraffic, hook.srv.URL, hook.srv.URL))
	p := New(operatorRule(operator), true, store, egressGuard(t, hook.hostPort()))
	p.WatchQuiet(20 * time.Millisecond)
	alerts := func() int { return len(hook.Bodies()) + len(operator.Bodies()) }

	begin := func() (*models.RequestContext, context.CancelFunc) {
		ctx, cancel := context.WithCancel(context.Background())
		rc := newTestRC()
		rc.Metadata[tenant.MetadataKeyOrgID] = "org-a"
		p.ProcessRequest(ctx, rc)
		return rc, cancel
	}
	first, cancelFirst := begin()
	defer cancelFirst()
	_, cancelSecond := begin()
	defer cancelSecond()
	time.Sleep(1300 * time.Millisecond)
	p.ProcessResponse(context.Background(), first)
	time.Sleep(1300 * time.Millisecond)
	if got := alerts(); got != 0 {
		t.Fatalf("%d alerts while a request was running", got)
	}
	cancelSecond() // it never reaches the end of the pipeline
	waitFor(t, "the alerts after the last request", func() bool { return alerts() == 3 })
	settle(t, p)
}
