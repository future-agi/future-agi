package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func spoolConfig(url string) *config.Config {
	cfg := seedConfig(url)
	cfg.Logging.RequestLogging.Enabled = true
	cfg.ControlPlane.WebhookSecret = "synthetic-webhook-secret"
	return cfg
}

func openRoot(t *testing.T, path string) *statedir.Root {
	t.Helper()
	root, err := statedir.Open(path, 1<<30)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { root.Close() })
	return root
}

// An install without Redis: the log of a paid call waited in memory when the
// gateway was killed, so the summary does not have its cost.
func TestSeedCountsWhatWaitedInAKilledGateway(t *testing.T) {
	path := t.TempDir()
	cfg := spoolConfig(controlPlane(t, true, 10))
	killed := openRoot(t, path)
	_, journal, _ := newLogSpool(cfg, nil, "", killed)
	entry, _ := json.Marshal(map[string]any{
		"request_id": "req-waited", "timestamp": time.Now().UTC(), "model": "m-1", "cost": 2.5,
		"metadata": map[string]string{"key_org_id": seedOrg},
	})
	journal.Add("req-waited", entry)
	killed.Close()

	for restart := 1; restart <= 2; restart++ { // it stays spooled until the control plane has it
		// The shipped install makes another webhook secret at each start.
		cfg.ControlPlane.WebhookSecret = fmt.Sprintf("synthetic-webhook-secret-%d", restart)
		root := openRoot(t, path)
		spool, _, key := newLogSpool(cfg, nil, "", root)
		tenants := tenant.NewStore()
		plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
		seedBudgetSpend(cfg, tenants, plugin, tracker, nil, spool, key)
		if got, _ := tracker.GetSpend("org", seedOrg); got != 12.5 {
			t.Fatalf("restart %d: seeded org spend = %v, want 12.5 (the summary's 10 plus the 2.5 that waited)", restart, got)
		}
		root.Close()
	}
}

// Every reader compares the spool with nil, so an off spool must be a nil
// interface.
func TestTheSpoolIsNilWhenItIsOff(t *testing.T) {
	root := openRoot(t, t.TempDir())
	off := map[string]func(*config.Config) *statedir.Root{
		"no Redis and no folder": func(*config.Config) *statedir.Root { return nil },
		"no request logs": func(cfg *config.Config) *statedir.Root {
			cfg.Logging.RequestLogging.Enabled = false
			return root
		},
	}
	for name, change := range off {
		cfg := spoolConfig("http://127.0.0.1:1")
		spool, journal, key := newLogSpool(cfg, nil, "", change(cfg))
		if spool != nil || journal != nil || key != nil {
			t.Errorf("%s: spool %v, journal %v, key of %d bytes", name, spool, journal, len(key))
		}
	}
	if spool, journal, key := newLogSpool(spoolConfig("http://127.0.0.1:1"), nil, "", root); spool == nil || journal == nil || len(key) == 0 {
		t.Error("the spool is off although there is a folder and a key")
	}
}

// lateControlPlane is away at first. Then it takes request logs and answers
// the spend summary with what it has recorded, a moment later, so that a log
// can arrive between the question and the answer.
type lateControlPlane struct {
	mu       sync.Mutex
	up       bool
	asked    int // for the summary, while it was away
	recorded float64
	got      map[string]int // logs by request id
}

func (c *lateControlPlane) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	summary := strings.Contains(r.URL.Path, "spend-summary")
	settings := strings.Contains(r.URL.Path, "org-configs")
	c.mu.Lock()
	up := c.up
	if !up && summary {
		c.asked++
	}
	c.mu.Unlock()
	if !up {
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}
	if settings {
		// Without its settings the gateway would hold the organization's logs longer.
		fmt.Fprintf(w, `{"status":true,"result":{%q:{}}}`, seedOrg)
		return
	}
	if summary {
		time.Sleep(200 * time.Millisecond)
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if summary {
		fmt.Fprintf(w, `{"status":true,"result":{"period":"monthly","period_start":%q,"orgs":{%q:{"total_spend":%v,"per_key":{},"per_user":{},"per_model":{}}}}}`,
			logspool.PeriodStart("monthly", time.Now()).Format(time.RFC3339), seedOrg, c.recorded)
		return
	}
	var batch struct {
		Logs []struct {
			RequestID string  `json:"request_id"`
			Cost      float64 `json:"cost"`
		} `json:"logs"`
	}
	_ = json.Unmarshal(body, &batch)
	for _, l := range batch.Logs {
		if c.got[l.RequestID]++; c.got[l.RequestID] == 1 {
			c.recorded += l.Cost
		}
	}
}

func (c *lateControlPlane) read(f func()) {
	c.mu.Lock()
	defer c.mu.Unlock()
	f()
}

// The control plane comes back after the seed's quick attempts. One log waited
// since before the start, one came to the spool during the outage.
func TestSpooledLogsCountOnceWhenTheControlPlaneComesBackLate(t *testing.T) {
	cp := &lateControlPlane{recorded: 10, got: map[string]int{}}
	srv := httptest.NewServer(cp)
	t.Cleanup(srv.Close)
	cfg := spoolConfig(srv.URL)
	spool, _, key := newLogSpool(cfg, nil, "", openRoot(t, t.TempDir()))
	put := func(id string, cost float64) {
		t.Helper()
		entry, _ := json.Marshal(map[string]any{"request_id": id, "timestamp": time.Now().UTC(), "cost": cost,
			"metadata": map[string]string{"key_org_id": seedOrg}})
		batch, _, err := logspool.NewBatch(key, time.Now(), []json.RawMessage{entry}, nil)
		if err != nil {
			t.Fatal(err)
		}
		if _, _, err := spool.Put(context.Background(), batch); err != nil {
			t.Fatal(err)
		}
	}
	put("req-before", 2.5)

	tenants := tenant.NewStore()
	plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
	seeder := newSpendSeeder(cfg, tenants, plugin, tracker, nil, spool, key)
	flusher := logging.NewLogFlusher(logging.FormatLogsWebhookURL(srv.URL), "", 5*time.Millisecond, 100)
	flusher.SetSpool(spool, key)
	flusher.HoldDrain(seeder.logsMayGo, &seeder.waiting.drains)
	go flusher.Run(context.Background())
	t.Cleanup(func() { flusher.Close(context.Background()) })
	go seeder.run()

	wait := func(what string, ok func() bool) {
		t.Helper()
		for deadline := time.Now().Add(time.Minute); !ok(); time.Sleep(20 * time.Millisecond) {
			if time.Now().After(deadline) {
				t.Fatalf("not reached: %s", what)
			}
			flusher.EnqueueEvent("ping", map[string]any{}) // a delivery asks for a drain
			seeder.Reseed()                                // do not wait out the pauses
		}
	}
	wait("the quick attempts are over", func() (over bool) {
		cp.read(func() { over = cp.asked > seedQuickAttempts })
		return over
	})
	put("req-during", 1)
	cp.read(func() { cp.up = true })
	if err := tenant.SyncFromControlPlane(context.Background(), srv.URL, "", tenants); err != nil {
		t.Fatal(err)
	}
	wait("the counters are seeded", func() bool {
		held, _ := plugin.SpendSeedHold()
		return !held
	})
	if got, _ := tracker.GetSpend("org", seedOrg); got != 13.5 {
		t.Errorf("seeded org spend = %v, want 13.5 (10 recorded, 2.5 and 1 that waited)", got)
	}
	wait("the logs are delivered", func() bool {
		st, err := spool.Stats(context.Background())
		return err == nil && st.Pending == 0
	})
	cp.read(func() {
		if cp.got["req-before"] != 1 || cp.got["req-during"] != 1 || cp.recorded != 13.5 {
			t.Errorf("the control plane got %v and recorded %v, want each log once and 13.5", cp.got, cp.recorded)
		}
	})
}

// The control plane has recorded a batch and its answer is still on the way: the
// batch waits as before, and the recorded spend has it already.
func TestALogWhoseDeliveryIsNotAnsweredYetCountsOnce(t *testing.T) {
	spool, _, key := newLogSpool(spoolConfig("http://127.0.0.1:1"), nil, "", openRoot(t, t.TempDir()))
	entry, _ := json.Marshal(map[string]any{"request_id": "req-1", "timestamp": time.Now().UTC(), "cost": 4,
		"metadata": map[string]string{"key_org_id": seedOrg}})
	batch, _, err := logspool.NewBatch(key, time.Now(), []json.RawMessage{entry}, nil)
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	if _, _, err := spool.Put(ctx, batch); err != nil {
		t.Fatal(err)
	}
	waiting := &waitingLogs{spool: spool, key: key}
	reads := 0
	summary, err := waiting.addTo(ctx, "monthly", func() (*tenant.SpendSummary, error) {
		if reads++; reads == 1 {
			waiting.drains.Add(1)
			time.AfterFunc(2*firstRereadWait, func() { // a look in between must wait, too
				defer waiting.drains.Add(1)
				lease, err := spool.Acquire(ctx)
				if err == nil {
					err = lease.Delivered(ctx, batch.ID)
				}
				if err != nil {
					t.Error(err)
				}
			})
		}
		return &tenant.SpendSummary{Period: "monthly", PeriodStart: logspool.PeriodStart("monthly", time.Now()).Format(time.RFC3339),
			Orgs: map[string]tenant.OrgSpendSummary{seedOrg: {TotalSpend: 4}}}, nil
	})
	if err != nil || summary.Orgs[seedOrg].TotalSpend != 4 || reads < 2 {
		t.Fatalf("spend = %+v, %v after %d reads; want 4 after another read", summary, err, reads)
	}
}

func TestWhenTheWaitingLogsMayGo(t *testing.T) {
	refused := &tenant.SpendSyncStatusError{StatusCode: http.StatusInternalServerError}
	away := &tenant.SpendSyncStatusError{StatusCode: http.StatusServiceUnavailable}
	for name, tc := range map[string]struct {
		does  func(*spendSeeder)
		after time.Duration // -1 is not in a day
	}{
		"the seed is over":                       {(*spendSeeder).letLogsGo, 0},
		"a period is seeded, another is not":     {func(s *spendSeeder) { s.periodSeeded("monthly", nil, nil) }, holdLogsFor},
		"the control plane refuses to tell it":   {func(s *spendSeeder) { s.failed(newSeedRetryLog(time.Now), 1, time.Second, refused) }, holdLogsFor},
		"the control plane is not there":         {func(s *spendSeeder) { s.failed(newSeedRetryLog(time.Now), 1, time.Second, away) }, -1},
		"the control plane cannot be reached":    {func(s *spendSeeder) { s.failed(newSeedRetryLog(time.Now), 1, time.Second, io.EOF) }, -1},
		"there is no control plane to read from": {func(s *spendSeeder) { s.cfg.ControlPlane.URL = ""; s.run() }, 0},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				cfg := spoolConfig("http://127.0.0.1:1")
				tenants := tenant.NewStore()
				plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
				seeder := newSpendSeeder(cfg, tenants, plugin, tracker, nil, nil, nil)
				start := time.Now()
				tc.does(seeder)
				select {
				case <-seeder.logsMayGo:
					if got := time.Since(start); got != tc.after {
						t.Errorf("after %v, want %v", got, tc.after)
					}
				case <-time.After(24 * time.Hour):
					if tc.after >= 0 {
						t.Error("never")
					}
				}
			})
		})
	}
}
