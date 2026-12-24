package main

// A log that the control plane has can still wait here, when its answer never came.
// While the control plane does not say so, a restarted gateway counts it twice. That
// ends when it does.

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// quickRecount shortens the waits before the recorded spend is read again.
func quickRecount(s *spendSeeder) {
	s.waiting.pauses.turn = 300 * time.Millisecond
	s.recountEvery, s.recountSettle = 300*time.Millisecond, 50*time.Millisecond
}

// recountPlane has recorded calls of 6 and 4, and takes no logs before takesLogs.
// The log of the 4 waits here as well, with one of 1 that is new, in a batch that
// the gateway knows to be in doubt or not.
type recountPlane struct {
	*sentLogs
	mu sync.Mutex
	// before and after are called once, before and after the next answer for the
	// spend.
	before, after func()
}

func newRecountPlane(t *testing.T, inDoubt bool) (*recountPlane, logspool.Spool, []byte) {
	t.Helper()
	cp := &recountPlane{sentLogs: newSentLogs(t, map[string]float64{"earlier": 6, "arrived": 4})}
	cp.logs = http.StatusUnauthorized
	answer := cp.Config.Handler
	cp.Config.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.Contains(r.URL.Path, "spend-summary") {
			answer.ServeHTTP(w, r)
			return
		}
		cp.mu.Lock()
		before, after := cp.before, cp.after
		cp.before, cp.after = nil, nil
		cp.mu.Unlock()
		if before != nil {
			before()
		}
		answer.ServeHTTP(w, r)
		if after != nil {
			after()
		}
	})
	spool, _, _, key := newLogSpool(spoolConfig(cp.URL), nil, "", openRoot(t, t.TempDir()))
	batch, _, err := logspool.NewBatch(key, time.Now(), []json.RawMessage{paidEntry("arrived", 4), paidEntry("not sent", 1)}, nil)
	if err == nil {
		batch.Unsure = inDoubt
		_, _, err = spool.Put(context.Background(), batch)
	}
	if err != nil {
		t.Fatal(err)
	}
	return cp, spool, key
}

// takesLogs makes the control plane take logs.
func (cp *recountPlane) takesLogs() {
	cp.sentLogs.mu.Lock()
	cp.logs = 0
	cp.sentLogs.mu.Unlock()
}

// recounted waits until the budgets are corrected.
func recounted(t *testing.T, s *spendSeeder) {
	t.Helper()
	for deadline := time.Now().Add(20 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		s.mu.Lock()
		doubts, running := s.doubts, s.recounting
		s.mu.Unlock()
		if doubts > 0 && !running {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("the budgets are not corrected (%d seeds)", doubts)
		}
	}
}

func TestALogThatTheControlPlaneHadStopsCountingTwice(t *testing.T) {
	cp, spool, key := newRecountPlane(t, true)
	seeder, flusher, spend := wireSeed(t, spoolConfig(cp.URL), spool, key)
	quickRecount(seeder)
	seeder.run()
	if got := spend(); got != 15 {
		t.Fatalf("the budget counts %v at the start, want 15: 4 twice, to be safe", got)
	}

	// A call before the second read, whose log is still in the buffer, and two
	// that end during it. The buffer is sent after the first of these.
	call := func(id string, cost float64) {
		rc := &models.RequestContext{RequestID: id, Model: "m-1", Metadata: map[string]string{"cost": fmt.Sprint(cost)}}
		seeder.budgetPlugin.ProcessResponse(context.Background(), rc)
		flusher.Enqueue(logging.TraceRecord{RequestID: id, Timestamp: time.Now(), Model: "m-1",
			Metadata: map[string]string{"cost": fmt.Sprint(cost), "key_org_id": seedOrg}})
	}
	call("before", 2)
	cp.mu.Lock()
	cp.before = func() {
		if !cp.has("before") {
			t.Error("the spend is read before the log of an earlier call was sent")
		}
		call("meanwhile", 16)
		flusher.Flush()
	}
	cp.after = func() { call("afterwards", 8) }
	cp.mu.Unlock()
	cp.takesLogs()
	recounted(t, seeder)
	if got := spend(); got != 37 {
		t.Errorf("the budget counts %v, want 37: 11 at the start, and calls of 2, 16 and 8", got)
	}
	flusher.Flush()
	if !cp.has("meanwhile") || !cp.has("afterwards") {
		t.Error("a log that waited for the read was not sent after it")
	}
}

// laterInDoubt leaves a log in doubt when the counters are noted.
type laterInDoubt struct {
	sender
	leave func()
}

func (s *laterInDoubt) Hold(held func(string) bool) {
	if held != nil {
		s.leave()
	}
}

// Another gateway can leave such a log behind before the spend is read.
func TestASecondReadThatIsInDoubtIsNotTheLast(t *testing.T) {
	cp, spool, key := newRecountPlane(t, false)
	seeder, _, spend := wireSeed(t, spoolConfig(cp.URL), spool, key)
	quickRecount(seeder)
	seeder.waiting.sender = &laterInDoubt{sender: sender{send: func(logspool.Lease) bool { return false }},
		leave: func() { unsureBatch(t, spool, key, "late", 1) }}
	if seeder.recount() {
		t.Error("the budgets count as corrected, and a log can still count twice")
	}
	if got := spend(); got != 0 {
		t.Errorf("the budget counts %v from that read, want 0", got)
	}
}

// A budget that is seeded so while the spend is read again can miss that read.
func TestASeedDuringTheSecondReadIsCorrectedToo(t *testing.T) {
	cp, spool, key := newRecountPlane(t, true)
	seeder, _, _ := wireSeed(t, spoolConfig(cp.URL), spool, key)
	quickRecount(seeder)
	seeder.run()
	var again atomic.Bool
	cp.mu.Lock()
	cp.before = func() {
		seeder.countedTwice()
		cp.mu.Lock()
		cp.before = func() { again.Store(true) }
		cp.mu.Unlock()
	}
	cp.mu.Unlock()
	cp.takesLogs()
	recounted(t, seeder)
	if !again.Load() {
		t.Error("the spend was not read again after that")
	}
}

// An org's settings can arrive when the budgets were corrected already. Its spend
// was read before that.
func TestALateOrgStopsCountingTwice(t *testing.T) {
	cp, spool, key := newRecountPlane(t, true)
	cfg := spoolConfig(cp.URL)
	cfg.Budgets.Enabled = false
	seeder, _, _ := wireSeed(t, cfg, spool, key)
	quickRecount(seeder)
	seeder.tenantStore.Set("another", &tenant.OrgConfig{})
	seeder.run()
	cp.takesLogs()
	recounted(t, seeder)

	seeder.tenantStore.Set(seedOrg, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 13, HardLimit: true}})
	refused := func() bool {
		return seeder.budgetPlugin.ProcessRequest(context.Background(), failClosedRequest(seedOrg)).Error != nil
	}
	for deadline := time.Now().Add(20 * time.Second); refused(); time.Sleep(10 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("11 of 13 are spent, and the org is still refused")
		}
	}
}

// Nothing lowers a counter in Redis, and other gateways count there too.
func TestRedisNeverCountsALogTwice(t *testing.T) {
	c, prefix := seedRedis(t)
	for name, before := range map[string]float64{"its counter is right": 11, "it has no counter": 0} {
		t.Run(name, func(t *testing.T) {
			cp, spool, key := newRecountPlane(t, true)
			cfg := spoolConfig(cp.URL)
			store := redisstate.NewBudgetStore(c, prefix+strings.ReplaceAll(name, " ", "")+":")
			tenants := tenant.NewStore()
			tenants.Set(seedOrg, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 100, HardLimit: true}})
			if before > 0 {
				store.RecordSpend(seedOrg, "org", "", "monthly", "m-1", before)
			}
			plugin, tracker := buildBudgetPlugin(cfg, tenants, store)
			ctx, cancel := context.WithCancel(context.Background())
			seeder := newSpendSeeder(cfg, tenants, plugin, tracker, store, spool, key).stopOn(ctx)
			quickRecount(seeder)
			t.Cleanup(func() { cancel(); seeder.background.Wait() })
			flusher := logging.NewLogFlusher(logging.FormatLogsWebhookURL(cp.URL), "", time.Hour, 100)
			flusher.SetSpool(spool, key)
			seeder.waiting.sender = flusher
			reseeder := newOrgReseeder(ctx, cp.URL, "", plugin)
			reseeder.waiting, reseeder.countedTwice = seeder.waiting, seeder.countedTwice

			shared := func() float64 { spend, _, _ := store.GetSpend(seedOrg, "org", "", "monthly"); return spend }
			seeder.run()
			reseeder.seed(seedOrg, nil, map[string]string{})
			if got := shared(); got > 11 {
				t.Errorf("Redis counts %v, and 11 are spent", got)
			}
			cp.takesLogs()
			recounted(t, seeder)
			if got := shared(); got != 11 {
				t.Errorf("Redis counts %v in the end, want 11", got)
			}
			if got, _ := tracker.GetSpend("org", seedOrg); got != 11 {
				t.Errorf("the gateway counts %v in the end, want 11", got)
			}
		})
	}
}
