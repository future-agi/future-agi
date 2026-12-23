package alerting

import (
	"context"
	"testing"
	"time"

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
