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
	"sync/atomic"
	"testing"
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
	_, journal, _, _ := newLogSpool(cfg, nil, "", killed)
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
		spool, _, _, key := newLogSpool(cfg, nil, "", root)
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
		spool, journal, _, key := newLogSpool(cfg, nil, "", change(cfg))
		if spool != nil || journal != nil || key != nil {
			t.Errorf("%s: spool %v, journal %v, key of %d bytes", name, spool, journal, len(key))
		}
	}
	if spool, journal, _, key := newLogSpool(spoolConfig("http://127.0.0.1:1"), nil, "", root); spool == nil || journal == nil || len(key) == 0 {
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
	spool, _, _, key := newLogSpool(cfg, nil, "", openRoot(t, t.TempDir()))
	put := func(id string, cost float64) {
		t.Helper()
		entry, _ := json.Marshal(map[string]any{"request_id": id, "timestamp": time.Now().UTC(), "cost": cost,
			"metadata": map[string]string{"key_org_id": seedOrg}})
		batch, _, err := logspool.NewBatch(key, time.Now(), []json.RawMessage{entry}, nil)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := spool.Put(context.Background(), batch); err != nil {
			t.Fatal(err)
		}
	}
	put("req-before", 2.5)

	tenants := tenant.NewStore()
	plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
	seeder := newSpendSeeder(cfg, tenants, plugin, tracker, nil, spool, key)
	flusher := logging.NewLogFlusher(logging.FormatLogsWebhookURL(srv.URL), "", 5*time.Millisecond, 100)
	flusher.SetSpool(spool, key)
	seeder.waiting.sender = flusher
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
	for name, holds := range map[string]bool{"a read that calls wait for": true, "a read after the start": false} {
		t.Run(name, func(t *testing.T) {
			spool, _, _, key := newLogSpool(spoolConfig("http://127.0.0.1:1"), nil, "", openRoot(t, t.TempDir()))
			id, ctx := waitingBatch(t, spool, key, "req-1", 4), context.Background()
			lease, err := spool.Acquire(ctx) // of the delivery
			if err != nil || lease == nil {
				t.Fatalf("no lease: %v", err)
			}
			if err := lease.Sending(ctx, id); err != nil {
				t.Fatal(err)
			}
			time.AfterFunc(300*time.Millisecond, func() {
				if err := lease.Delivered(ctx, id); err != nil {
					t.Error(err)
				}
				lease.Release(ctx)
			})
			if got := spendRead(t, newWaitingLogs(spool, key, 0), holds, func() float64 { return 4 }); got != 4 {
				t.Errorf("spend = %v; want 4", got)
			}
		})
	}
}

// sender stands in for the flusher.
type sender struct {
	sends int
	send  func(lease logspool.Lease) bool
}

func (s *sender) Flush() bool                { return true }
func (s *sender) Lost() logging.Lost         { return logging.Lost{} }
func (s *sender) Watch(logging.SpendWatcher) {}
func (s *sender) HoldNew(now func()) func() bool {
	now()
	return func() bool { return true }
}
func (s *sender) SendUnsure(_ context.Context, lease logspool.Lease) bool {
	s.sends++
	return s.send(lease)
}

// waitingBatch puts one log into spool. unsureBatch puts one that the control plane
// may have.
func waitingBatch(t *testing.T, spool logspool.Spool, key []byte, id string, cost float64) (batch string) {
	t.Helper()
	return putLog(t, spool, key, id, cost, false)
}

func unsureBatch(t *testing.T, spool logspool.Spool, key []byte, id string, cost float64) (batch string) {
	t.Helper()
	return putLog(t, spool, key, id, cost, true)
}

func putLog(t *testing.T, spool logspool.Spool, key []byte, id string, cost float64, unsure bool) (batch string) {
	t.Helper()
	b, _, err := logspool.NewBatch(key, time.Now(), []json.RawMessage{paidEntry(id, cost)}, nil)
	if err == nil {
		b.Unsure = unsure
		_, err = spool.Put(context.Background(), b)
	}
	if err != nil {
		t.Fatal(err)
	}
	return b.ID
}

// recordedSpend asks waiting for the month's spend, of which read is recorded, and
// spendRead too: holds says whether calls are held until it is known.
func recordedSpend(t *testing.T, waiting *waitingLogs, read func() float64) float64 {
	t.Helper()
	return spendRead(t, waiting, true, read)
}

func spendRead(t *testing.T, waiting *waitingLogs, holds bool, read func() float64) float64 {
	t.Helper()
	summary, err := waiting.addTo(context.Background(), spendQuery{period: "monthly", holds: func() bool { return holds },
		read: func(context.Context) (*tenant.SpendSummary, error) {
			return &tenant.SpendSummary{Period: "monthly", PeriodStart: logspool.PeriodStart("monthly", time.Now()).Format(time.RFC3339),
				Orgs: map[string]tenant.OrgSpendSummary{seedOrg: {TotalSpend: read()}}}, nil
		}})
	if err != nil {
		t.Fatal(err)
	}
	return summary.Orgs[seedOrg].TotalSpend
}

// The logs of new calls are sent during a read too. The control plane records one,
// the answer does not come, and the log waits.
func TestALogSentInVainDuringTheReadCountsOnce(t *testing.T) {
	spool, _, _, key := newLogSpool(spoolConfig("http://127.0.0.1:1"), nil, "", openRoot(t, t.TempDir()))
	waiting, id, reads := newWaitingLogs(spool, key, 0), "", 0
	s := &sender{send: func(lease logspool.Lease) bool { return lease.Delivered(context.Background(), id) == nil }}
	waiting.sender = s
	got := recordedSpend(t, waiting, func() float64 {
		if reads++; reads == 1 {
			id = unsureBatch(t, spool, key, "req-1", 4)
		}
		return 4
	})
	if got != 4 || reads != 2 || s.sends != 1 {
		t.Errorf("the spend is %v after %d reads and %d sends, want 4 after 2 and 1", got, reads, s.sends)
	}
}

// The control plane answers for the spend and takes no logs. No read waits for it,
// and each org's own one does not try again.
func TestReadsDoNotWaitForAControlPlaneThatTakesNoLogs(t *testing.T) {
	spool, _, _, key := newLogSpool(spoolConfig("http://127.0.0.1:1"), nil, "", openRoot(t, t.TempDir()))
	unsureBatch(t, spool, key, "req-1", 1)
	waiting := newWaitingLogs(spool, key, 0)
	s := &sender{send: func(logspool.Lease) bool { return false }}
	waiting.sender = s
	for range 3 {
		if got := recordedSpend(t, waiting, func() float64 { return 4 }); got != 5 {
			t.Errorf("the spend is %v, want the recorded 4 and the 1 that waits", got)
		}
	}
	if s.sends != 1 {
		t.Errorf("the control plane was asked to take the logs %d times, want once", s.sends)
	}
}

// Many batches wait, and the control plane needs a moment for the spend. None is
// sent meanwhile, so that one read is enough.
func TestNoWaitingLogIsSentWhileTheSpendIsRead(t *testing.T) {
	const many = 40
	var recorded, reads, during atomic.Int64
	var reading atomic.Bool
	cp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.Contains(r.URL.Path, "spend-summary") {
			reads.Add(1)
			reading.Store(true)
			time.Sleep(300 * time.Millisecond)
			reading.Store(false)
			fmt.Fprintf(w, `{"status":true,"result":{"period":"monthly","period_start":%q,"orgs":{%q:{"total_spend":%d}}}}`,
				logspool.PeriodStart("monthly", time.Now()).Format(time.RFC3339), seedOrg, recorded.Load())
			return
		}
		if reading.Load() {
			during.Add(1)
		}
		time.Sleep(10 * time.Millisecond)
		recorded.Add(1)
	}))
	t.Cleanup(cp.Close)
	cfg := spoolConfig(cp.URL)
	spool, _, _, key := newLogSpool(cfg, nil, "", openRoot(t, t.TempDir()))
	for i := range many {
		waitingBatch(t, spool, key, fmt.Sprint("req-", i), 1)
	}
	seeder, _, spend := startSeed(t, cfg, spool, key)
	seeder.run()
	if got := spend(); got != many {
		t.Errorf("the budget counts %v calls, want %d", got, many)
	}
	if reads.Load() != 1 || during.Load() != 0 {
		t.Errorf("the spend was read %d times, and %d batches were sent meanwhile", reads.Load(), during.Load())
	}
	for deadline := time.Now().Add(20 * time.Second); recorded.Load() < many; time.Sleep(10 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("%d of %d batches were sent after it", recorded.Load(), many)
		}
	}
}

// sentLogs is a control plane that has recorded some spend and takes request
// logs. Of a request it has already, it counts nothing.
type sentLogs struct {
	*httptest.Server
	mu       sync.Mutex
	recorded float64
	costs    map[string]float64 // by request id
	spend    int                // status of the spend summary, 0 for its answer
	logs     int                // status of the log webhook
	lost     int                // status that comes instead of its answer, after it took the logs
}

func newSentLogs(t *testing.T, costs map[string]float64) *sentLogs {
	t.Helper()
	c := &sentLogs{costs: costs}
	for _, cost := range costs {
		c.recorded += cost
	}
	c.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		c.mu.Lock()
		defer c.mu.Unlock()
		if strings.Contains(r.URL.Path, "spend-summary") {
			if c.spend != 0 {
				w.WriteHeader(c.spend)
				return
			}
			fmt.Fprintf(w, `{"status":true,"result":{"period":%q,"period_start":%q,"orgs":{%q:{"total_spend":%v,"per_key":{},"per_user":{},"per_model":{}}}}}`,
				r.URL.Query().Get("period"), logspool.PeriodStart(r.URL.Query().Get("period"), time.Now()).Format(time.RFC3339), seedOrg, c.recorded)
			return
		}
		if c.logs != 0 {
			w.WriteHeader(c.logs)
			return
		}
		var batch struct {
			Logs []struct {
				RequestID string  `json:"request_id"`
				Cost      float64 `json:"cost"`
			} `json:"logs"`
		}
		_ = json.NewDecoder(r.Body).Decode(&batch)
		for _, l := range batch.Logs {
			if _, known := c.costs[l.RequestID]; !known && l.RequestID != "" {
				c.costs[l.RequestID] = l.Cost
				c.recorded += l.Cost
			}
		}
		if c.lost != 0 {
			w.WriteHeader(c.lost)
		}
	}))
	t.Cleanup(c.Close)
	return c
}

func (c *sentLogs) has(id string) bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	_, ok := c.costs[id]
	return ok
}

func paidEntry(id string, cost float64) json.RawMessage {
	entry, _ := json.Marshal(map[string]any{"request_id": id, "timestamp": time.Now().UTC(), "cost": cost,
		"metadata": map[string]string{"key_org_id": seedOrg}})
	return entry
}

// startSeed wires a flusher and a seed on spool, as main does, and starts the
// flusher.
func startSeed(t *testing.T, cfg *config.Config, spool logspool.Spool, key []byte) (*spendSeeder, *logging.LogFlusher, func() float64) {
	t.Helper()
	seeder, flusher, spend := wireSeed(t, cfg, spool, key)
	go flusher.Run(context.Background())
	t.Cleanup(func() { flusher.Close(context.Background()) })
	return seeder, flusher, spend
}

func wireSeed(t *testing.T, cfg *config.Config, spool logspool.Spool, key []byte) (*spendSeeder, *logging.LogFlusher, func() float64) {
	t.Helper()
	tenants := tenant.NewStore()
	plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
	ctx, cancel := context.WithCancel(context.Background())
	seeder := newSpendSeeder(cfg, tenants, plugin, tracker, nil, spool, key).stopOn(ctx)
	t.Cleanup(func() { cancel(); seeder.background.Wait() })
	flusher := logging.NewLogFlusher(logging.FormatLogsWebhookURL(cfg.ControlPlane.URL), "", 5*time.Millisecond, 100)
	flusher.SetSpool(spool, key)
	seeder.waiting.sendWith(flusher)
	return seeder, flusher, func() float64 { spend, _ := tracker.GetSpend("org", seedOrg); return spend }
}

// The control plane had stored the logs of a batch, and the gateway was killed
// before the answer came. The next one still has them: they waited in memory, or
// in the spool.
func TestLogsThatArrivedBeforeTheKillCountOnce(t *testing.T) {
	for name, wait := range map[string]func(t *testing.T, cfg *config.Config, path string){
		"in memory": func(t *testing.T, cfg *config.Config, path string) {
			root := openRoot(t, path)
			_, journal, _, _ := newLogSpool(cfg, nil, "", root)
			journal.Add("arrived", paidEntry("arrived", 4))
			journal.Add("not sent", paidEntry("not sent", 1))
			root.Close()
		},
		"in the spool": func(t *testing.T, cfg *config.Config, path string) {
			root := openRoot(t, path)
			spool, _, _, key := newLogSpool(cfg, nil, "", root)
			batch, _, err := logspool.NewBatch(key, time.Now(), []json.RawMessage{paidEntry("arrived", 4), paidEntry("not sent", 1)}, nil)
			if err == nil {
				_, err = spool.Put(context.Background(), batch)
			}
			if err != nil {
				t.Fatal(err)
			}
			root.Close()
		},
	} {
		for status, want := range map[int]float64{
			0: 11, // it takes them: 6 and 4 were recorded, 1 is new
			// It refuses to say, and answers for the spend. The budget does not wait,
			// and is on the safe side. With a wrong secret the answer is a 400.
			http.StatusUnauthorized:          15,
			http.StatusBadRequest:            15,
			http.StatusRequestEntityTooLarge: 15,
		} {
			t.Run(fmt.Sprintf("%s, log webhook %d", name, status), func(t *testing.T) {
				cp := newSentLogs(t, map[string]float64{"earlier": 6, "arrived": 4})
				cp.logs = status
				cfg, path := spoolConfig(cp.URL), t.TempDir()
				wait(t, cfg, path)
				spool, _, _, key := newLogSpool(cfg, nil, "", openRoot(t, path))
				// The read comes before the first delivery.
				seeder, _, spend := wireSeed(t, cfg, spool, key)
				if got := seeded(t, seeder, spend); got != want {
					t.Errorf("the budget counts %v, want %v", got, want)
				}
			})
		}
	}
}

// seeded is the spend after a read, for which no budget waits long.
func seeded(t *testing.T, seeder *spendSeeder, spend func() float64) float64 {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	seeder.stopOn(ctx)
	seeder.run()
	if held, why := seeder.budgetPlugin.SpendSeedHold(); held {
		t.Fatalf("the budgets are held still: %v", why)
	}
	return spend()
}

// The control plane stored logs and its answers did not come: the proxy in front of it
// said 504. Then it is well again, and a gateway reads the recorded spend: the one that
// sent the logs, one that starts, or one that ran all the time beside it.
func TestLogsThatGotNoAnswerCountOnce(t *testing.T) {
	const logs = 6
	for name, open := range map[string]func(t *testing.T, cfg *config.Config) (logspool.Spool, []byte){
		"folder": func(t *testing.T, cfg *config.Config) (logspool.Spool, []byte) {
			spool, _, _, key := newLogSpool(cfg, nil, "", openRoot(t, t.TempDir()))
			return spool, key
		},
		"Redis": func(t *testing.T, cfg *config.Config) (logspool.Spool, []byte) {
			client, prefix := seedRedis(t)
			spool, _, _, key := newLogSpool(cfg, client, prefix, nil)
			return spool, key
		},
	} {
		for _, reader := range []string{"the one that sent them", "one that starts", "one beside it"} {
			t.Run(name+"/"+reader, func(t *testing.T) {
				cp := newSentLogs(t, map[string]float64{"earlier": 6})
				cp.lost = http.StatusGatewayTimeout
				cfg := spoolConfig(cp.URL)
				spool, key := open(t, cfg)
				_, sent, _ := wireSeed(t, cfg, spool, key)
				seeder, beside, spend := wireSeed(t, cfg, spool, key)
				if got := seeded(t, seeder, spend); got != 6 {
					t.Fatalf("the budget counts %v, want 6", got)
				}
				for i := range logs {
					unanswered(t, sent, spool, int64(i+1), fmt.Sprint("req-", i))
				}
				cp.mu.Lock()
				cp.lost = 0
				cp.mu.Unlock()
				seeder, _, spend = wireSeed(t, cfg, spool, key)
				switch reader {
				case "the one that sent them":
					seeder.waiting.sender = sent
				case "one beside it":
					seeder.waiting.sender = beside
				}
				if got := seeded(t, seeder, spend); got != 6+logs {
					t.Errorf("the budget counts %v, want %d", got, 6+logs)
				}
			})
		}
	}
}

// unanswered sends one log until it waits in spool as the n-th batch.
func unanswered(t *testing.T, flusher *logging.LogFlusher, spool logspool.Spool, n int64, id string) {
	t.Helper()
	flusher.Enqueue(logging.TraceRecord{RequestID: id, Timestamp: time.Now(), Model: "m-1", AuthKeyID: "key-1",
		Metadata: map[string]string{"cost": "1", "key_org_id": seedOrg}})
	ctx, cancel := context.WithCancel(context.Background())
	over := make(chan struct{})
	go func() { defer close(over); flusher.Run(ctx) }()
	defer func() { cancel(); <-over }()
	for deadline := time.Now().Add(20 * time.Second); ; time.Sleep(5 * time.Millisecond) {
		if st, err := spool.Stats(context.Background()); err == nil && st.Pending == n {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("%s does not wait in the spool", id)
		}
	}
}

// Two gateways share a Redis. One was killed while it sent a batch that the control
// plane then had, and the other one had read the spend before.
func TestAnotherGatewayKnowsWhichLogAKilledOneWasSending(t *testing.T) {
	cp := newSentLogs(t, map[string]float64{"earlier": 6, "arrived": 4})
	cfg := spoolConfig(cp.URL)
	client, prefix := seedRedis(t)
	spool, _, _, key := newLogSpool(cfg, client, prefix, nil)
	seeder, _, spend := wireSeed(t, cfg, spool, key)
	if got := seeded(t, seeder, spend); got != 10 {
		t.Fatalf("the budget counts %v, want the recorded 10", got)
	}
	waitingBatch(t, spool, key, "waits", 1)
	id := waitingBatch(t, spool, key, "arrived", 4)
	lease, err := spool.Acquire(context.Background())
	if err != nil || lease == nil {
		t.Fatalf("no lease: %v", err)
	}
	if err := lease.Sending(context.Background(), id); err != nil {
		t.Fatal(err)
	}
	lease.Release(context.Background()) // or it runs out
	fresh, _, spendOfFresh := wireSeed(t, cfg, spool, key)
	fresh.waiting.sender = seeder.waiting.sender
	if got := seeded(t, fresh, spendOfFresh); got != 11 {
		t.Errorf("the budget counts %v, want 11: the recorded 10 and the 1 that waits", got)
	}
}

// The recorded spend takes too long, and the control plane takes logs all the
// time. The waiting ones go, also when no new call is made.
func TestWaitingLogsGoAlthoughTheSpendCannotBeRead(t *testing.T) {
	cp := newSentLogs(t, map[string]float64{})
	cp.spend = http.StatusGatewayTimeout
	cfg := spoolConfig(cp.URL)
	spool, _, _, key := newLogSpool(cfg, nil, "", openRoot(t, t.TempDir()))
	for _, id := range []string{"one", "two", "three"} {
		waitingBatch(t, spool, key, id, 1)
	}
	ctx, cancel := context.WithCancel(context.Background())
	seeder, _, _ := startSeed(t, cfg, spool, key)
	seeder.stopOn(ctx)
	over := make(chan struct{})
	go func() { defer close(over); seeder.run() }()
	t.Cleanup(func() { cancel(); <-over; seeder.background.Wait() })
	for _, id := range []string{"one", "two", "three"} {
		for deadline := time.Now().Add(20 * time.Second); !cp.has(id); time.Sleep(10 * time.Millisecond) {
			if time.Now().After(deadline) {
				t.Fatalf("%s still waits", id)
			}
		}
	}
	if held, _ := seeder.budgetPlugin.SpendSeedHold(); !held {
		t.Error("the budgets are open although the spend was never read")
	}
}
