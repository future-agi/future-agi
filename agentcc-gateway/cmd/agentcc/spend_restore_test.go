package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"math/rand/v2"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestSpendSeedRestoresDistinctPeriodsIndependently(t *testing.T) {
	for _, delayed := range []string{"monthly", "daily"} {
		t.Run(delayed, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				budgets := config.BudgetsConfig{Enabled: true, Org: &config.BudgetLevelConfig{Period: "daily"}}
				tracker := budget.NewTracker(budgets)
				delayedLoads, otherLoads := 0, 0
				fetch := func(_ context.Context, period string) (*tenant.SpendSummary, error) {
					if period == delayed {
						delayedLoads++
						if delayedLoads < 7 {
							return nil, context.DeadlineExceeded
						}
					} else {
						otherLoads++
					}
					return &tenant.SpendSummary{
						Period: period, PeriodStart: budget.PeriodStart(period, time.Now().UTC()).Format(time.RFC3339),
						Orgs: map[string]tenant.OrgSpendSummary{"one": {TotalSpend: 3}},
					}, nil
				}
				var restores atomic.Int32
				restore := func(summary *tenant.SpendSummary) {
					restores.Add(1)
					if summary.Period != "monthly" {
						t.Errorf("tenant restore period = %q, want monthly", summary.Period)
					}
				}
				ctx, cancel := context.WithTimeout(t.Context(), 2*time.Minute)
				defer cancel()
				done := make(chan bool, 1)
				go func() { done <- runSpendSeed(ctx, budgets, tracker, restore, fetch) }()
				synctest.Wait()

				wantDaily, wantRestores := 3.0, int32(0)
				if delayed == "daily" {
					wantDaily, wantRestores = 0, 1
				}
				if daily, _ := tracker.GetSpend("org", ""); daily != wantDaily {
					t.Errorf("while %s retries: daily spend = %v, want %v", delayed, daily, wantDaily)
				}
				if got := restores.Load(); got != wantRestores {
					t.Errorf("while %s retries: tenant restores = %d, want %d", delayed, got, wantRestores)
				}
				select {
				case <-done:
					t.Fatal("completion must wait for both periods")
				default:
				}
				if !<-done {
					t.Fatal("expected completion after both periods succeeded")
				}
				if got := restores.Load(); got != 1 || delayedLoads != 7 || otherLoads != 1 {
					t.Fatalf("tenant restores = %d, delayed loads = %d, other loads = %d; want 1, 7, 1", got, delayedLoads, otherLoads)
				}
				if daily, _ := tracker.GetSpend("org", ""); daily != 3 {
					t.Errorf("global daily spend = %v, want 3", daily)
				}
			})
		})
	}
}

func TestSpendSeedRetryTimerUsesJitterThroughSeventhAttempt(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		// Draw a quarter of each jitter range, including the truncated range at the cap.
		randN := func(span time.Duration) time.Duration { return span / 4 }
		waits := []time.Duration{
			1900 * time.Millisecond, 3800 * time.Millisecond, 7600 * time.Millisecond,
			15200 * time.Millisecond, 27750 * time.Millisecond, 27750 * time.Millisecond,
		}
		summary := &tenant.SpendSummary{
			Period: "total", PeriodStart: time.Time{}.Format(time.RFC3339),
			Orgs: map[string]tenant.OrgSpendSummary{},
		}
		var last time.Time
		attempts := 0
		fetch := func(ctx context.Context, _ string) (*tenant.SpendSummary, error) {
			now := time.Now()
			if deadline, ok := ctx.Deadline(); !ok || deadline.Sub(now) != 30*time.Second {
				t.Fatal("expected a fresh 30-second request deadline")
			}
			if attempts > len(waits) {
				t.Fatal("expected retries to end on the successful fetch")
			}
			if attempts > 0 {
				if got, want := now.Sub(last), waits[attempts-1]; got != want {
					t.Fatalf("retry %d wait = %s, want %s", attempts, got, want)
				}
			}
			attempts++
			last = now
			if attempts <= len(waits) {
				return nil, errors.New("spend summary not ready")
			}
			return summary, nil
		}
		if got := loadSpendSummary(t.Context(), "total", fetch, randN); got != summary || attempts != 7 {
			t.Fatalf("expected the successful seventh fetch, got %d attempts", attempts)
		}
	})
}

func TestSpendSeedRestoresOnlyTheRequestedCurrentWindow(t *testing.T) {
	for _, first := range []string{"crosses midnight", "different period"} {
		t.Run(first, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				budgets := config.BudgetsConfig{Enabled: true, DefaultPeriod: "daily", Org: &config.BudgetLevelConfig{Period: "daily"}}
				tracker := budget.NewTracker(budgets)
				midnight := budget.PeriodStart("daily", time.Now().UTC()).AddDate(0, 0, 1)
				time.Sleep(time.Until(midnight.Add(-time.Second)))
				attempts, restores := 0, 0
				fetch := func(_ context.Context, period string) (*tenant.SpendSummary, error) {
					attempts++
					now := time.Now().UTC()
					if attempts == 1 {
						if first == "crosses midnight" {
							time.Sleep(2 * time.Second)
						} else {
							period = "monthly"
						}
					} else if attempts > 2 {
						t.Fatal("expected the second snapshot to complete the seed")
					}
					return &tenant.SpendSummary{
						Period: period, PeriodStart: budget.PeriodStart(period, now).Format(time.RFC3339),
						Orgs: map[string]tenant.OrgSpendSummary{"one": {TotalSpend: 12}},
					}, nil
				}
				restore := func(summary *tenant.SpendSummary) {
					restores++
					if attempts != 2 || summary.Period != "daily" || !summary.CurrentAt(time.Now()) {
						t.Fatal("restore must receive the current daily snapshot")
					}
				}
				if !runSpendSeed(t.Context(), budgets, tracker, restore, fetch) || attempts != 2 || restores != 1 {
					t.Fatalf("fetches = %d, restores = %d; want 2, 1", attempts, restores)
				}
				if total, _ := tracker.GetSpend("org", ""); total != 12 {
					t.Errorf("daily spend = %v, want 12", total)
				}
			})
		})
	}
}

func TestSpendSeedRefreshesOnlyGlobalSpendWhenRestoreCrossesMidnight(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		budgets := config.BudgetsConfig{Enabled: true, DefaultPeriod: "daily", Org: &config.BudgetLevelConfig{Period: "daily"}}
		tracker := budget.NewTracker(budgets)
		midnight := budget.PeriodStart("daily", time.Now().UTC()).AddDate(0, 0, 1)
		time.Sleep(time.Until(midnight.Add(-time.Second)))
		loads, restores := 0, 0
		fetch := func(_ context.Context, period string) (*tenant.SpendSummary, error) {
			loads++
			if period != "daily" || loads > 2 {
				t.Fatalf("unexpected fetch %d for %q", loads, period)
			}
			return &tenant.SpendSummary{
				Period: period, PeriodStart: budget.PeriodStart(period, time.Now().UTC()).Format(time.RFC3339),
				Orgs: map[string]tenant.OrgSpendSummary{"one": {TotalSpend: float64(loads)}},
			}, nil
		}
		restore := func(summary *tenant.SpendSummary) {
			restores++
			if loads != 1 || !summary.CurrentAt(time.Now()) {
				t.Fatal("tenant restore must receive the current snapshot before midnight")
			}
			time.Sleep(time.Until(midnight))
		}
		if !runSpendSeed(t.Context(), budgets, tracker, restore, fetch) || loads != 2 || restores != 1 {
			t.Fatalf("daily fetches = %d, tenant restores = %d; want 2, 1", loads, restores)
		}
		if total, _ := tracker.GetSpend("org", ""); total != 2 {
			t.Errorf("global spend after midnight = %v, want 2", total)
		}
	})
}

func TestSpendSeedCompletesOnlyWithCurrentOrgBalances(t *testing.T) {
	const current = `"period":"total","period_start":"0001-01-01T00:00:00Z"`
	const completed = `"msg":"spend snapshots loaded"`
	for _, tc := range []struct{ name, fields, outcome string }{
		{"missing orgs", current, "missing_orgs"},
		{"null orgs", current + `,"orgs":null`, "missing_orgs"},
		{"stale window", `"period":"total","period_start":"2000-01-01T00:00:00Z","orgs":{}`, "stale_window"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var logs bytes.Buffer
			prev := slog.Default()
			slog.SetDefault(slog.New(slog.NewJSONHandler(&logs, nil)))
			defer slog.SetDefault(prev)

			// Decode both HTTP responses before entering the virtual-clock retry loop.
			decode := func(fields string) *tenant.SpendSummary {
				t.Helper()
				cp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
					_, _ = w.Write([]byte(`{"status":true,"result":{` + fields + `}}`))
				}))
				defer cp.Close()
				summary, err := tenant.SyncSpendFromControlPlane(t.Context(), cp.URL, "", "total")
				if err != nil {
					t.Fatal(err)
				}
				return summary
			}
			responses := []*tenant.SpendSummary{decode(tc.fields), decode(current + `,"orgs":{}`)}
			synctest.Test(t, func(t *testing.T) {
				budgets := config.BudgetsConfig{Enabled: true, DefaultPeriod: "total", Org: &config.BudgetLevelConfig{Period: "total"}}
				attempts, restores := 0, 0
				fetch := func(context.Context, string) (*tenant.SpendSummary, error) {
					if attempts >= len(responses) {
						t.Fatal("expected the explicit empty map to complete the seed")
					}
					attempts++
					return responses[attempts-1], nil
				}
				restore := func(summary *tenant.SpendSummary) {
					restores++
					if summary != responses[1] || summary.Orgs == nil {
						t.Fatal("restore must receive the explicit empty map from the second response")
					}
					if bytes.Contains(logs.Bytes(), []byte(completed)) {
						t.Fatal("spend sync completion must follow restore")
					}
				}
				if !runSpendSeed(t.Context(), budgets, budget.NewTracker(budgets), restore, fetch) || attempts != 2 || restores != 1 {
					t.Fatalf("fetches = %d, restores = %d; want 2, 1", attempts, restores)
				}
				if !bytes.Contains(logs.Bytes(), []byte(`"outcome":"`+tc.outcome+`"`)) {
					t.Errorf("expected a rejected attempt with outcome %q", tc.outcome)
				}
				if n := bytes.Count(logs.Bytes(), []byte(completed)); n != 1 {
					t.Errorf("completion records = %d, want 1", n)
				}
			})
		})
	}
}

func TestSpendSeedWarnCadence(t *testing.T) {
	const responseBody = "control plane response detail"
	cp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("period") == "daily" {
			w.WriteHeader(http.StatusForbidden)
		}
		_, _ = w.Write([]byte(responseBody))
	}))
	defer cp.Close()
	_, refused := tenant.SyncSpendFromControlPlane(t.Context(), cp.URL, "", "daily")
	_, malformed := tenant.SyncSpendFromControlPlane(t.Context(), cp.URL, "", "monthly")
	failures := []struct {
		err     error
		outcome string
		status  int
	}{
		{refused, "http_status", http.StatusForbidden},
		{context.DeadlineExceeded, "timeout", 0},
		{malformed, "decode", http.StatusOK},
	}
	synctest.Test(t, func(t *testing.T) {
		var logs bytes.Buffer
		prev := slog.Default()
		slog.SetDefault(slog.New(slog.NewJSONHandler(&logs, nil)))
		defer slog.SetDefault(prev)

		// The injected test clock runs through three warning intervals. The
		// parent deadline interrupts the pending retry, not an active fetch.
		start := time.Now()
		ctx, cancel := context.WithTimeout(t.Context(), 14*time.Minute)
		defer cancel()
		attempts := 0
		var wantWarnings []int
		nextWarn := start.Add(2 * time.Minute)
		fetch := func(context.Context, string) (*tenant.SpendSummary, error) {
			attempts++
			if now := time.Now(); !now.Before(nextWarn) {
				wantWarnings = append(wantWarnings, attempts)
				nextWarn = now.Add(5 * time.Minute)
			}
			return nil, failures[(attempts-1)%len(failures)].err
		}
		if summary := loadSpendSummary(ctx, "monthly", fetch, rand.N[time.Duration]); summary != nil || time.Since(start) != 14*time.Minute {
			t.Fatal("expected the seed to stop at cancellation without a summary")
		}
		if bytes.Contains(logs.Bytes(), []byte(responseBody)) {
			t.Fatal("spend seed logs must omit response bodies")
		}
		var infos, warnings []int
		for _, line := range bytes.Split(bytes.TrimSpace(logs.Bytes()), []byte{'\n'}) {
			var rec struct {
				Level   string `json:"level"`
				Message string `json:"msg"`
				Attempt int    `json:"attempt"`
				Outcome string `json:"outcome"`
				Status  int    `json:"http_status"`
			}
			if err := json.Unmarshal(line, &rec); err != nil {
				t.Fatal(err)
			}
			if rec.Attempt < 1 || rec.Attempt > attempts {
				t.Fatalf("unexpected attempt number %d", rec.Attempt)
			}
			want := failures[(rec.Attempt-1)%len(failures)]
			if rec.Outcome != want.outcome || rec.Status != want.status {
				t.Errorf("attempt %d: got %s/%d, want %s/%d", rec.Attempt, rec.Outcome, rec.Status, want.outcome, want.status)
			}
			switch {
			case rec.Level == "INFO" && rec.Message == "spend seed attempt":
				infos = append(infos, rec.Attempt)
			case rec.Level == "WARN" && rec.Message == "spend seed still failing":
				warnings = append(warnings, rec.Attempt)
			default:
				t.Fatalf("unexpected seed log: %s", line)
			}
		}
		if len(infos) != attempts {
			t.Fatalf("INFO records = %d, want %d", len(infos), attempts)
		}
		for i, attempt := range infos {
			if attempt != i+1 {
				t.Fatalf("INFO record %d has attempt %d", i+1, attempt)
			}
		}
		if len(wantWarnings) != 3 || !slices.Equal(warnings, wantWarnings) {
			t.Errorf("WARN attempts = %v, want %v", warnings, wantWarnings)
		}
	})
}

func TestGlobalOrgSpendRestore(t *testing.T) {
	tracker := budget.NewTracker(config.BudgetsConfig{Org: &config.BudgetLevelConfig{Period: "monthly"}})
	start := budget.PeriodStart("monthly", time.Now().UTC())
	summary := &tenant.SpendSummary{
		Period: "monthly", PeriodStart: start.Format(time.RFC3339),
		Orgs: map[string]tenant.OrgSpendSummary{
			"one": {TotalSpend: 5, PerModel: map[string]float64{"shared": 3, "a": 2}},
			"two": {TotalSpend: 7, PerModel: map[string]float64{"shared": 6, "b": 1}},
		},
	}
	wantModels := map[string]float64{"shared": 9, "a": 2, "b": 1}
	for i := 0; i < 2; i++ {
		seedGlobalOrgSpend(tracker, "monthly", "monthly", summary)
		total, models := tracker.GetSpend("org", "")
		if total != 12 || !reflect.DeepEqual(models, wantModels) {
			t.Fatalf("restore %d: got %v %v, want 12 %v", i+1, total, models, wantModels)
		}
	}
	summary.PeriodStart = start.AddDate(0, -1, 0).Format(time.RFC3339)
	delete(summary.Orgs, "two")
	seedGlobalOrgSpend(tracker, "monthly", "monthly", summary)
	if total, _ := tracker.GetSpend("org", ""); total != 12 {
		t.Fatalf("previous window changed current spend to %v", total)
	}
}

func TestGlobalOrgSpendRestoreUsesTheConfiguredPeriodName(t *testing.T) {
	// An unrecognised name is tracked as monthly but keyed by its own name.
	tracker := budget.NewTracker(config.BudgetsConfig{Org: &config.BudgetLevelConfig{Period: "billing-cycle"}})
	start := budget.PeriodStart("monthly", time.Now().UTC())
	summary := &tenant.SpendSummary{
		Period: "monthly", PeriodStart: start.Format(time.RFC3339),
		Orgs: map[string]tenant.OrgSpendSummary{"one": {TotalSpend: 4}},
	}
	seedGlobalOrgSpend(tracker, "monthly", "billing-cycle", summary)
	if total, _ := tracker.GetSpend("org", ""); total != 4 {
		t.Fatalf("got %v, want 4", total)
	}
}
