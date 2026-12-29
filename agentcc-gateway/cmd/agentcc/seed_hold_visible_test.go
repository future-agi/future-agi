package main

// OME-1159: a spend seed that keeps failing must not hold every blocking
// budget silently. Each failure class (the summary timing out, the summary
// over the size bound, the control plane refusing the admin token) logs an
// ERROR "spend seed failed: <reason>", counts in the seed failure metric,
// shows as the held reason in the budget plugin's hold status (which /readyz
// and /-/health report) and keeps blocking budgets failing closed (503
// budget_state_unavailable). Once the cause is fixed, an operator re-seed runs
// the seed at once and lifts the hold.

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Modes of heldSeedControlPlane.
const (
	cpAnswers int64 = iota
	cpSlow
	cpOversize
	cpRefusesToken
)

// heldSeedControlPlane answers the spend summary as mode says: the summary
// (failClosedOrg over its $5 budget), slower than the page timeout, a body
// over the 10 MiB bound with no paging, or 401 for the admin token.
func heldSeedControlPlane(t *testing.T, mode *atomic.Int64) (string, *atomic.Int64) {
	t.Helper()
	served := new(atomic.Int64)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch mode.Load() {
		case cpSlow:
			select {
			case <-r.Context().Done():
			case <-time.After(5 * time.Second):
			}
			return
		case cpOversize:
			w.Write([]byte(`{"status":true,"result":{"period":"monthly","orgs":{"org-pad":{"total_spend":0,"per_key":{`))
			pad := strings.Repeat("k", 1000)
			for i := 0; i < 11*1024; i++ {
				fmt.Fprintf(w, `%q:0.01,`, fmt.Sprintf("%s-%d", pad, i))
			}
			w.Write([]byte(`"last":0}}}}}`))
			return
		case cpRefusesToken:
			w.WriteHeader(http.StatusUnauthorized)
			w.Write([]byte(`{"detail":"synthetic refusal"}`))
			return
		}
		fmt.Fprintf(w, `{"status":true,"result":{"period":"monthly","period_start":%q,"orgs":{%q:{"total_spend":%v,"per_key":{},"per_user":{},"per_model":{},"per_team":{},"per_tag":{}}}}}`,
			logspool.PeriodStart("monthly", time.Now()).Format(time.RFC3339), failClosedOrg, failClosedOrgSpent)
		served.Add(1)
	}))
	t.Cleanup(srv.Close)
	return srv.URL, served
}

func familyValue(fams []metrics.Family, name string, labels map[string]string) (float64, bool) {
	for _, f := range fams {
		if f.Name != name {
			continue
		}
		for _, s := range f.Samples {
			match := true
			for k, v := range labels {
				if s.Labels[k] != v {
					match = false
				}
			}
			if match {
				return s.Value, true
			}
		}
	}
	return 0, false
}

func TestOME1159FailingSpendSeedIsLoudVisibleFailsClosedAndRecoversOnReseed(t *testing.T) {
	for _, tc := range []struct {
		name, reason, label string
		mode                int64
	}{
		{"summary slower than the page timeout", "summary timeout", "summary_timeout", cpSlow},
		{"summary over the size bound without paging", "summary too large", "summary_too_large", cpOversize},
		{"control plane refuses the admin token", "control-plane auth refused", "control_plane_auth_refused", cpRefusesToken},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if tc.mode == cpSlow {
				// Only the slow case is about the page timeout. Shortened for
				// the others, an 11 MiB body read on a loaded machine would
				// fail as a timeout instead of the class under test.
				prevTimeout := tenant.SpendSummaryPageTimeout
				tenant.SpendSummaryPageTimeout = 300 * time.Millisecond
				t.Cleanup(func() { tenant.SpendSummaryPageTimeout = prevTimeout })
			}
			capture := &seedLogCapture{}
			prev := slog.Default()
			slog.SetDefault(slog.New(slog.NewJSONHandler(capture, &slog.HandlerOptions{Level: slog.LevelDebug})))
			t.Cleanup(func() { slog.SetDefault(prev) })

			mode := new(atomic.Int64)
			mode.Store(tc.mode)
			cpURL, served := heldSeedControlPlane(t, mode)
			cfg := config.DefaultConfig()
			cfg.ControlPlane.URL = cpURL
			cfg.Budgets = config.BudgetsConfig{Enabled: false, DefaultPeriod: "monthly"}
			tenants := tenant.NewStore()
			tenants.Set(failClosedOrg, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, HardLimit: true}})
			tenants.Set(failClosedFreeOrg, &tenant.OrgConfig{})
			plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
			plugin.RequireSpendSeed()
			ctx, stop := context.WithCancel(context.Background())
			seeder := newSpendSeeder(cfg, tenants, plugin, tracker, nil, nil, nil).stopOn(ctx)
			ran := make(chan struct{})
			go func() {
				seeder.run()
				close(ran)
			}()
			t.Cleanup(func() {
				// Stop the seed, its retry and its alarm rather than let them
				// log into later tests.
				stop()
				<-ran
				seeder.background.Wait()
			})
			check := func(org string) (int, string) {
				if err := plugin.ProcessRequest(context.Background(), failClosedRequest(org)).Error; err != nil {
					return err.Status, err.Code
				}
				return http.StatusOK, ""
			}

			// The ERROR line names the reason class. Waited for as the line
			// itself, not on a clock: a loaded machine only makes it later.
			errLine := capture.await(t, "an ERROR \"spend seed failed: "+tc.reason+"\" line", 2*time.Minute, isSeedError(tc.reason))
			if errLine["reason"] != tc.label {
				t.Errorf("ERROR line reason attr %v, want %s: %v", errLine["reason"], tc.label, errLine)
			}
			for _, l := range capture.snapshot() {
				if raw := fmt.Sprint(l); strings.Contains(raw, "synthetic refusal") {
					t.Errorf("a seed line carries the control plane's response body: %s", raw)
				}
			}

			// The metric counts the failure by reason; the held gauge runs.
			fams := plugin.SpendSeedMetrics()
			if v, ok := familyValue(fams, "agentcc_budget_spend_seed_failures_total", map[string]string{"reason": tc.label}); !ok || v < 1 {
				t.Errorf("agentcc_budget_spend_seed_failures_total{reason=%q} = %v (present %v), want >= 1: %+v", tc.label, v, ok, fams)
			}
			if v, ok := familyValue(fams, "agentcc_budget_held_seconds", nil); !ok || v <= 0 {
				t.Errorf("agentcc_budget_held_seconds = %v (present %v), want > 0 while held", v, ok)
			}

			// The hold status (read by /readyz and /-/health) names the reason.
			if held, reason := plugin.SpendSeedHold(); !held || reason != tc.reason {
				t.Errorf("SpendSeedHold() = %v %q, want held with %q", held, reason, tc.reason)
			}
			if got := budgetplugin.HoldSummary(plugin.SpendSeedHold()); got != "budgets held: spend seed failing: "+tc.reason {
				t.Errorf("hold summary %q", got)
			}

			// Fail-closed: the blocking budget is still 503; a call with no budget is served.
			if status, code := check(failClosedOrg); status != http.StatusServiceUnavailable || code != "budget_state_unavailable" {
				t.Fatalf("a blocking org budget while the seed fails: %d %s, want 503 budget_state_unavailable", status, code)
			}
			if status, _ := check(failClosedFreeOrg); status != http.StatusOK {
				t.Fatalf("a call with no budget while the seed fails: %d, want served", status)
			}

			// The cause is fixed; the operator's re-seed runs the seed now,
			// well inside the 2 s wait before the next scheduled attempt.
			mode.Store(cpAnswers)
			if !seeder.Reseed() {
				t.Fatal("Reseed() = false while the budgets are held")
			}
			waitFor(t, "the re-seed lifting the hold", 1500*time.Millisecond, func() bool {
				status, code := check(failClosedOrg)
				return status == http.StatusTooManyRequests && code == "org_budget_exceeded"
			})
			if served.Load() == 0 {
				t.Fatal("the hold lifted without the summary being read")
			}
			if held, _ := plugin.SpendSeedHold(); held {
				t.Error("SpendSeedHold() still held after the seed succeeded")
			}
			if v, _ := familyValue(plugin.SpendSeedMetrics(), "agentcc_budget_held_seconds", nil); v != 0 {
				t.Errorf("agentcc_budget_held_seconds = %v after the seed succeeded, want 0", v)
			}
			if seeder.Reseed() {
				t.Error("Reseed() = true with nothing held")
			}
		})
	}
}

// GUARD: a seed that succeeds at once logs no ERROR, counts no failure and
// reports no hold; and before its first failure a pending seed reports
// itself pending, not failing.
func TestOME1159SpendSeedThatSucceedsIsQuiet(t *testing.T) {
	capture := &seedLogCapture{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(capture, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })

	mode := new(atomic.Int64)
	cpURL, served := heldSeedControlPlane(t, mode)
	cfg := config.DefaultConfig()
	cfg.ControlPlane.URL = cpURL
	cfg.Budgets = config.BudgetsConfig{Enabled: false, DefaultPeriod: "monthly"}
	tenants := tenant.NewStore()
	tenants.Set(failClosedOrg, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, HardLimit: true}})
	plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
	plugin.RequireSpendSeed()
	if held, reason := plugin.SpendSeedHold(); !held || reason != "" {
		t.Fatalf("before the first attempt SpendSeedHold() = %v %q, want held, no failure", held, reason)
	}
	if got := budgetplugin.HoldSummary(plugin.SpendSeedHold()); got != "budgets held: spend seed pending" {
		t.Fatalf("hold summary before the first attempt %q", got)
	}
	seeder := newSpendSeeder(cfg, tenants, plugin, tracker, nil, nil, nil)
	seeder.run()
	if served.Load() != 1 {
		t.Fatalf("summary served %d times", served.Load())
	}
	if held, _ := plugin.SpendSeedHold(); held {
		t.Fatal("held after the seed succeeded")
	}
	if got := budgetplugin.HoldSummary(plugin.SpendSeedHold()); got != "" {
		t.Fatalf("hold summary after the seed %q, want empty", got)
	}
	for _, l := range capture.snapshot() {
		if l["level"] == "ERROR" || l["level"] == "WARN" {
			t.Errorf("a seed that succeeded logged %v", l)
		}
	}
	for _, f := range plugin.SpendSeedMetrics() {
		if f.Name == "agentcc_budget_spend_seed_failures_total" {
			for _, s := range f.Samples {
				if s.Value != 0 {
					t.Errorf("failure counted for a seed that succeeded: %+v", s)
				}
			}
		}
	}
}

func TestOME1159SeedFailureReasonClasses(t *testing.T) {
	for _, tc := range []struct {
		err    error
		reason string
	}{
		{fmt.Errorf("spend sync: %w", tenant.ErrSpendSummaryTooLarge), "summary too large"},
		{&tenant.SpendSyncStatusError{StatusCode: 401, Body: "x"}, "control-plane auth refused"},
		{&tenant.SpendSyncStatusError{StatusCode: 403, Body: "x"}, "control-plane auth refused"},
		{&tenant.SpendSyncStatusError{StatusCode: 503, Body: "x"}, "control plane unreachable"},
		{&tenant.SpendSyncStatusError{StatusCode: 500, Body: "x"}, "bad response"},
		{fmt.Errorf("spend sync: control plane unreachable: %w", &url.Error{Op: "Get", URL: "http://cp.invalid", Err: context.DeadlineExceeded}), "summary timeout"},
		{fmt.Errorf("spend sync: reading response: %w", context.DeadlineExceeded), "summary timeout"},
		{fmt.Errorf("spend sync: control plane unreachable: %w", &url.Error{Op: "Get", URL: "http://cp.invalid", Err: errors.New("refused")}), "control plane unreachable"},
		{errors.New("spend sync: parsing response: unexpected EOF"), "bad response"},
		{errors.New("spend sync: response status=false"), "bad response"},
	} {
		if got := seedFailureReason(tc.err); got != tc.reason {
			t.Errorf("seedFailureReason(%v) = %q, want %q", tc.err, got, tc.reason)
		}
	}
}

// An attempt (all its pages) can outlast the ten minutes an ERROR is promised
// in: the seed's alarm logs "spend seed failed: <reason>" at ERROR whenever
// none has been logged for five minutes, so while the seed fails an ERROR
// comes every five minutes (at most one alarm tick late), well inside ten.
func TestOME1159SpendSeedErrorComesAtLeastEveryTenMinutesDuringALongAttempt(t *testing.T) {
	capture := &seedLogCapture{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(capture, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })

	clock := time.Date(2026, 11, 29, 12, 0, 0, 0, time.UTC)
	l := newSeedRetryLog(func() time.Time { return clock })
	l.stillFailing() // before any failure, at once: nothing to say
	l.failed(1, seedMaxBackoff, fmt.Errorf("spend sync: %w", tenant.ErrSpendSummaryTooLarge))
	l.attemptStarted(2)
	var errorsAt []time.Duration
	start := clock
	seen := len(capture.snapshot())
	for step := 0; step < 60; step++ { // a 30-minute attempt, the alarm ticking every 30 s
		clock = clock.Add(seedAlarmTick)
		l.stillFailing()
		lines := capture.snapshot()
		for _, line := range lines[seen:] {
			if line["level"] != "ERROR" || !strings.HasPrefix(line["msg"].(string), "spend seed failed: summary too large; ") || line["reason"] != "summary_too_large" {
				t.Fatalf("alarm line %v, want an ERROR \"spend seed failed: summary too large\"", line)
			}
			errorsAt = append(errorsAt, clock.Sub(start))
		}
		seen = len(lines)
	}
	want := []time.Duration{300 * time.Second, 600 * time.Second, 900 * time.Second, 1200 * time.Second, 1500 * time.Second, 1800 * time.Second}
	if fmt.Sprint(errorsAt) != fmt.Sprint(want) {
		t.Fatalf("alarm ERRORs at %v after the first failure, want %v (every five minutes)", errorsAt, want)
	}
}
