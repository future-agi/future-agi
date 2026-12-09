package main

// OME-1159: (a) the spend seed stops on shutdown: its retry loop and its
// alarm both end when the server's shutdown context is cancelled, while the
// seed is still failing, and the blocking budgets stay held (a shutdown never
// lifts the hold); (b) the seed is loud from its start: an INFO "spend seed
// started (attempt N)" opens each attempt, and an ERROR "spend seed failed:
// <reason>" comes within ten minutes with room to spare even while the first
// attempt, read in many pages, has not finished.

import (
	"context"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// seedExitBackstop bounds how long a stopped seed's goroutines may take to
// end. They end on the cancel itself; this only fails a seed that never does.
const seedExitBackstop = 10 * time.Second

func shutdownSeeder(t *testing.T, handler http.HandlerFunc) (*spendSeeder, context.CancelFunc, *seedLogCapture) {
	t.Helper()
	capture := &seedLogCapture{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(capture, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)
	cfg := config.DefaultConfig()
	cfg.ControlPlane.URL = srv.URL
	cfg.Budgets = config.BudgetsConfig{Enabled: false, DefaultPeriod: "monthly"}
	tenants := tenant.NewStore()
	tenants.Set(failClosedOrg, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, HardLimit: true}})
	plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
	plugin.RequireSpendSeed()
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	return newSpendSeeder(cfg, tenants, plugin, tracker, nil, nil, nil).stopOn(ctx), cancel, capture
}

// waitClosed fails the test unless done is closed within seedExitBackstop.
func waitClosed(t *testing.T, what string, done <-chan struct{}) {
	t.Helper()
	select {
	case <-done:
	case <-time.After(seedExitBackstop):
		t.Fatalf("%s: still running %s after the shutdown context was cancelled", what, seedExitBackstop)
	}
}

// backgroundDone is closed once every goroutine the seeder started (its alarm,
// its background retry) has returned.
func backgroundDone(s *spendSeeder) <-chan struct{} {
	done := make(chan struct{})
	go func() {
		s.background.Wait()
		close(done)
	}()
	return done
}

func isSeedError(reasonPrefix string) func(map[string]any) bool {
	return func(l map[string]any) bool {
		msg, _ := l["msg"].(string)
		return l["level"] == "ERROR" && strings.HasPrefix(msg, "spend seed failed: "+reasonPrefix)
	}
}

func refuseToken(w http.ResponseWriter, _ *http.Request) {
	w.WriteHeader(http.StatusUnauthorized)
	w.Write([]byte(`{"detail":"synthetic refusal"}`))
}

func TestOME1159SpendSeedStopsOnShutdownWhileFailing(t *testing.T) {
	t.Run("foreground attempts and the alarm", func(t *testing.T) {
		seeder, cancel, capture := shutdownSeeder(t, refuseToken)
		ran := make(chan struct{})
		go func() {
			seeder.run()
			close(ran)
		}()
		started := capture.await(t, "the first attempt's INFO", time.Minute, func(l map[string]any) bool {
			return l["msg"] == "spend seed started (attempt 1)" && l["level"] == "INFO"
		})
		if started["attempt"] != float64(1) {
			t.Errorf("start line %v, want attempt 1", started)
		}
		capture.await(t, "the first failure's ERROR", time.Minute, isSeedError("control-plane auth refused"))

		cancel() // the seed is waiting before its second attempt
		waitClosed(t, "the seed's foreground attempts", ran)
		waitClosed(t, "the seed's alarm", backgroundDone(seeder))
		if held, _ := seeder.budgetPlugin.SpendSeedHold(); !held {
			t.Fatal("the hold lifted on shutdown, without the summary being read")
		}
	})

	t.Run("background retry waiting for its next attempt", func(t *testing.T) {
		seeder, cancel, _ := shutdownSeeder(t, refuseToken)
		retryLog := newSeedRetryLog(time.Now)
		seeder.goBackground(func() { seeder.alarm(retryLog) })
		seeder.goBackground(func() { seeder.retrySeedSummary("monthly", nil, time.Hour, seedQuickAttempts+1, retryLog) })
		cancel()
		waitClosed(t, "the background retry and the alarm", backgroundDone(seeder))
		if held, _ := seeder.budgetPlugin.SpendSeedHold(); !held {
			t.Fatal("the hold lifted on shutdown")
		}
	})

	t.Run("background retry in the middle of an attempt", func(t *testing.T) {
		prevTimeout := tenant.SpendSummaryPageTimeout
		tenant.SpendSummaryPageTimeout = 5 * time.Minute // the cancel, not the page timeout, ends the attempt
		t.Cleanup(func() { tenant.SpendSummaryPageTimeout = prevTimeout })
		asked := make(chan struct{}, 16)
		seeder, cancel, capture := shutdownSeeder(t, func(w http.ResponseWriter, r *http.Request) {
			asked <- struct{}{}
			<-r.Context().Done() // never answers
		})
		retryLog := newSeedRetryLog(time.Now)
		seeder.goBackground(func() { seeder.alarm(retryLog) })
		seeder.goBackground(func() {
			seeder.retrySeedSummary("monthly", nil, time.Millisecond, seedQuickAttempts+1, retryLog)
		})
		select {
		case <-asked:
		case <-time.After(time.Minute):
			t.Fatal("the background retry never asked for the summary")
		}
		cancel()
		waitClosed(t, "the background retry and the alarm", backgroundDone(seeder))
		for _, l := range capture.snapshot() {
			if l["level"] == "ERROR" {
				t.Errorf("an attempt cut off by shutdown logged %v: it did not fail", l)
			}
		}
		if held, _ := seeder.budgetPlugin.SpendSeedHold(); !held {
			t.Fatal("the hold lifted on shutdown")
		}
	})
}

// A first attempt read in many pages can run for its whole ten-minute bound
// before it fails. The alarm does not wait for that failure: five minutes
// after the seed started, while that attempt still runs, it logs "spend seed
// failed: summary not read yet" at ERROR naming the running attempt, and again
// every five minutes, so the ten-minute promise holds with minutes to spare.
// The attempt's own failure, when it comes, still logs its ERROR at once.
func TestOME1159SpendSeedErrorWithinTenMinutesWithSlackDuringALongFirstAttempt(t *testing.T) {
	capture := &seedLogCapture{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(capture, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })

	clock := time.Date(2026, 11, 29, 12, 0, 0, 0, time.UTC)
	start := clock
	l := newSeedRetryLog(func() time.Time { return clock })
	l.attemptStarted(1)
	lines := capture.snapshot()
	if len(lines) != 1 || lines[0]["level"] != "INFO" || lines[0]["msg"] != "spend seed started (attempt 1)" {
		t.Fatalf("attempt start lines %v, want one INFO \"spend seed started (attempt 1)\"", lines)
	}

	const slack = 4 * time.Minute // an ERROR at least every 10m - slack
	var errorsAt []time.Duration
	last := start
	seen := 1
	for step := 0; step < 19; step++ { // the attempt runs 9.5 minutes, the alarm ticking every 30 s
		clock = clock.Add(seedAlarmTick)
		l.stillFailing()
		lines = capture.snapshot()
		for _, line := range lines[seen:] {
			msg, _ := line["msg"].(string)
			if line["level"] != "ERROR" || !strings.HasPrefix(msg, "spend seed failed: summary not read yet; ") || line["reason"] != "summary_not_read_yet" || !strings.Contains(msg, "attempt 1 running for ") {
				t.Fatalf("alarm line %v, want an ERROR \"spend seed failed: summary not read yet\" naming the running attempt 1", line)
			}
			if gap := clock.Sub(last); gap > 10*time.Minute-slack {
				t.Fatalf("ERROR %s after the previous (or the start), want within %s", gap, 10*time.Minute-slack)
			}
			errorsAt = append(errorsAt, clock.Sub(start))
			last = clock
		}
		seen = len(lines)
	}
	if want := []time.Duration{5 * time.Minute}; fmt.Sprint(errorsAt) != fmt.Sprint(want) {
		t.Fatalf("alarm ERRORs at %v into the attempt, want %v", errorsAt, want)
	}

	// The attempt fails at its ten-minute bound: the failure's own ERROR,
	// though the alarm's came five minutes ago.
	clock = start.Add(10 * time.Minute)
	l.failed(1, seedFirstBackoff, fmt.Errorf("spend sync: reading response: %w", context.DeadlineExceeded))
	lines = capture.snapshot()
	if got := lines[len(lines)-1]; got["level"] != "ERROR" || !strings.HasPrefix(got["msg"].(string), "spend seed failed: summary timeout; ") {
		t.Fatalf("the first failure logged %v, want its ERROR \"spend seed failed: summary timeout\"", got)
	}
}
