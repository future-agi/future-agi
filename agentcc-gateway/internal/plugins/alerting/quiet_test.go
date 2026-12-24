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

// Without the timer (a gateway with Redis) a pause is reported when it ends.
func TestAPauseIsReportedWithTheRequestThatEndsIt(t *testing.T) {
	org, operator := newBodyRecorder(t), newBodyRecorder(t)
	store := tenant.NewStore()
	store.Set("org-a", r7OrgAlerting(t, noTraffic, org.srv.URL, org.srv.URL))
	p := New(operatorRule(operator), true, store, egressGuard(t, org.hostPort()))
	failedRequests(p, "org-a", 1)
	if got := len(org.Bodies()) + len(operator.Bodies()); got != 0 {
		t.Fatalf("%d alerts with the first request", got)
	}
	time.Sleep(1100 * time.Millisecond)
	failedRequests(p, "org-a", 1)
	settle(t, p)
	if o, op := len(org.Bodies()), len(operator.Bodies()); o != 2 || op != 1 {
		t.Fatalf("a pause of a window sent %d alerts of the org and %d of the operator, want one for each channel (2 and 1)", o, op)
	}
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
