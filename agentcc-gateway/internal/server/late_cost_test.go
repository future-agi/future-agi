package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost/finalcosttest"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// lateCosts lets a gateway's stopped streams wait for their cost, on a clock that the
// test sets. The provider tells told, or answers status when that is set.
type lateCosts struct {
	*managedTestGateway
	mu     sync.Mutex
	clock  time.Time
	told   map[string]float64 // USD by generation id
	status int
	asked  []string // the Authorization of each lookup
	store  finalcost.Store
	redis  *redisstate.Client // nil for a ledger in memory
	prefix string
}

var lateLookups = []time.Duration{2 * time.Second, 10 * time.Second, time.Minute}

var lateLedgers = []string{"memory", "redis"}

func (l *lateCosts) now() time.Time {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.clock
}

// waitForCosts lets g's calls wait, with its credits and the calls in memory or in Redis.
func waitForCosts(t *testing.T, g *managedTestGateway, ledger string, bookers ...finalcost.Booker) *lateCosts {
	t.Helper()
	l := &lateCosts{managedTestGateway: g, clock: time.Now(), told: map[string]float64{}}
	var store finalcost.Store = &finalcosttest.Store{}
	if ledger == "redis" {
		prefix := fmt.Sprintf("test:late:%d:", time.Now().UnixNano())
		client := r7AgentRedis(t, prefix)
		l.redis, l.prefix = client, prefix
		g.ledger = creditsplugin.NewOrgLedger(redisstate.NewManagedCreditStore(client, prefix))
		g.credits.SetOrgLedger(g.ledger, true)
		store = redisstate.NewFinalCostStore(client, prefix)
	}
	var costs http.HandlerFunc = func(w http.ResponseWriter, r *http.Request) {
		l.mu.Lock()
		defer l.mu.Unlock()
		l.asked = append(l.asked, r.Header.Get("Authorization"))
		usd, known := l.told[r.URL.Query().Get("id")]
		switch {
		case l.status != 0:
			w.WriteHeader(l.status)
		case !known:
			w.WriteHeader(http.StatusNotFound)
		default:
			fmt.Fprintf(w, `{"data":{"id":%q,"model":%q,"total_cost":%g}}`, r.URL.Query().Get("id"), limitModel, usd)
		}
	}
	g.managed.costs.Store(&costs)
	l.store = store
	l.askWith(store, g.srv.handlers.registry, bookers...)
	return l
}

func (l *lateCosts) askWith(store finalcost.Store, registry *providers.Registry, bookers ...finalcost.Booker) {
	l.credits.SetLateCosts(creditsplugin.LateCosts{
		Store: store, Limits: finalcost.Limits{Pending: 10, PendingPerOrg: 10}, Lookups: lateLookups, Bookers: bookers, Now: l.now,
		Payer: l.srv.handlers.LateCostPayer, Log: l.srv.handlers.LogLateCost,
		Cost: func(ctx context.Context, rec finalcost.Record) (int64, error) {
			return registry.GenerationCost(ctx, rec.Provider, models.CostLookup{GenerationID: rec.GenerationID, Credential: rec.Credential})
		},
	})
}

// after moves the clock and lets the worker work on what is due.
func (l *lateCosts) after(d time.Duration) {
	l.mu.Lock()
	l.clock = l.clock.Add(d)
	l.mu.Unlock()
	for l.credits.LateCostWorker().Step(context.Background()) {
	}
}

func (l *lateCosts) lookups() int {
	l.mu.Lock()
	defer l.mu.Unlock()
	return len(l.asked)
}

// records are the settlements of the organization.
func (l *lateCosts) records(t *testing.T) (records []map[string]any) {
	t.Helper()
	if l.redis == nil {
		for _, r := range l.outbox("org-m") {
			fields := map[string]any{}
			for k, v := range r {
				fields[k] = v
			}
			records = append(records, fields)
		}
		return records
	}
	for _, m := range l.redis.Redis().XRange(context.Background(), l.prefix+"mc:{org-m}:outbox", "-", "+").Val() {
		records = append(records, m.Values)
	}
	return records
}

func (l *lateCosts) expect(t *testing.T, when string, spent int64, waits bool) {
	t.Helper()
	if a := l.account(t, "org-m"); a.SpentMicros != spent || (a.HeldMicros > 0) != waits {
		t.Fatalf("%s: spent %d, held %d; want %d, and waits %v", when, a.SpentMicros, a.HeldMicros, spent, waits)
	}
}

func eachLateCase(t *testing.T, f func(t *testing.T, surface, ledger string)) {
	for _, ledger := range lateLedgers {
		for _, surface := range managedSurfaces {
			t.Run(ledger+surface, func(t *testing.T) { f(t, surface, ledger) })
		}
	}
}

// A stopped stream is charged what its provider says that it cost, once, on credits
// and on the budget of its key.
func TestStoppedStreamIsChargedItsFinalCost(t *testing.T) {
	eachLateCase(t, func(t *testing.T, surface, ledger string) {
		g, spent, keyBudget := newKeyBudgetGatewayWith(t, "1.00")
		l := waitForCosts(t, g, ledger, keyBudget)
		g.ledger.SetMicros("org-m", auth.USDToMicros(5))

		stopStream(g, surface, limitModel, 32_000, "gen-1", "gen-1")
		l.expect(t, "at the stop", 0, true)
		l.after(2 * time.Second)
		l.expect(t, "when the cost is not known", 0, true)
		l.told["gen-1"] = 0.001
		l.after(8 * time.Second)
		l.expect(t, "after the first cost", 0, true)
		l.told["gen-1"] = 0.002
		l.after(5 * time.Second)
		l.expect(t, "after another cost", 0, true)
		l.after(45 * time.Second)
		l.expect(t, "at the final cost", 2_100, false)
		if got := spent(); got != 2_100 {
			t.Errorf("the key's budget counts %d, want 2100", got)
		}
		if records := l.records(t); len(records) != 1 || records[0]["billed_micros"] != "2100" || records[0]["upstream_micros"] != "2000" || records[0]["cost_source"] != "provider_reported" {
			t.Errorf("records %v", records)
		}
		n := l.lookups()
		for _, key := range l.asked {
			if key != "Bearer fagi-openrouter-key" {
				t.Errorf("asked with %q", key)
			}
		}
		l.after(time.Hour)
		if l.expect(t, "an hour later", 2_100, false); l.lookups() != n || spent() != 2_100 {
			t.Errorf("%d more lookups, the key's budget counts %d", l.lookups()-n, spent())
		}
	})
}

// sendSettlementTwice sends the next settlement twice and keeps the second answer, as
// go-redis does when the first one is lost.
func (l *lateCosts) sendSettlementTwice() {
	l.ledger = creditsplugin.NewOrgLedger(&twiceLedger{Ledger: l.ledger.Ledger()})
	l.credits.SetOrgLedger(l.ledger, true)
}

type twiceLedger struct {
	billing.Ledger
	sent atomic.Bool
}

func (t *twiceLedger) Settle(ctx context.Context, org, hold string, rec billing.Settlement) (billing.SettleResult, error) {
	res, err := t.Ledger.Settle(ctx, org, hold, rec)
	if err == nil && t.sent.CompareAndSwap(false, true) {
		return t.Ledger.Settle(ctx, org, hold, rec)
	}
	return res, err
}

// The budget of the key counts a settlement that is sent twice once.
func TestLateSettlementSentTwiceCountsOnTheKeyBudget(t *testing.T) {
	eachLateCase(t, func(t *testing.T, surface, ledger string) {
		g, spent, keyBudget := newKeyBudgetGatewayWith(t, "1.00")
		l := waitForCosts(t, g, ledger, keyBudget)
		g.ledger.SetMicros("org-m", auth.USDToMicros(5))
		l.sendSettlementTwice()
		l.told["gen-1"] = 0.002
		stopStream(g, surface, limitModel, 32_000, "gen-1", "gen-1")
		for range 5 {
			l.after(20 * time.Second)
		}
		l.expect(t, "at the final cost", 2_100, false)
		if got := spent(); got != 2_100 {
			t.Errorf("the key's budget counts %d, want 2100", got)
		}
	})
}

// Without a final cost a stopped stream costs its fallback. A stream that broke off
// costs what it does without a wait.
func TestStreamWithoutAFinalCost(t *testing.T) {
	broken := func(http.ResponseWriter, *http.Request, string) {
		time.Sleep(100 * time.Millisecond) // the text arrives first
		panic(http.ErrAbortHandler)
	}
	for name, tc := range map[string]struct {
		stopped bool
		status  int
		costs   map[string]float64
		lookups int
	}{
		"stopped, no cost":           {true, 0, nil, 3},
		"stopped, a cost of 0":       {true, 0, map[string]float64{"gen-1": 0}, 3},
		"stopped, a refused lookup":  {true, http.StatusForbidden, nil, 1},
		"broken off, a cost of 0":    {false, 0, map[string]float64{"gen-1": 0}, 3},
		"broken off, a refused look": {false, http.StatusForbidden, nil, 1},
	} {
		t.Run(name, func(t *testing.T) {
			eachLateCase(t, func(t *testing.T, surface, ledger string) {
				send := func(g *managedTestGateway) {
					g.ledger.SetMicros("org-m", auth.USDToMicros(5))
					if tc.stopped {
						stopStream(g, surface, limitModel, 32_000, "gen-1", "gen-1")
						return
					}
					up := lateCostUpstream("gen-1", "gen-1", broken)
					g.managed.streamWith.Store(&up)
					g.send(surface, fmt.Sprintf(`{"model":%q,"stream":true,"max_tokens":32000,"messages":[{"role":"user","content":"hi"}]}`, limitModel), nil)
				}
				plain := newManagedTestGateway(t, managedOptIn())
				send(plain)
				want, _ := settledAccount(t, plain)
				if want <= 0 || (tc.stopped && want != holdAt(4_096)) {
					t.Fatalf("without a wait it costs %d", want)
				}

				l := waitForCosts(t, newManagedTestGateway(t, managedOptIn()), ledger)
				l.status, l.told = tc.status, tc.costs
				send(l.managedTestGateway)
				l.expect(t, "at the end of the stream", 0, true)
				for range 5 {
					l.after(20 * time.Second)
				}
				l.expect(t, "after the longest wait", want, false)
				if n := l.lookups(); n < 1 || n > tc.lookups+1 || len(l.records(t)) != 1 {
					t.Errorf("%d lookups, %d records", n, len(l.records(t)))
				}
			})
		})
	}
}

// Other calls are settled when they end.
func TestCompleteStreamDoesNotWait(t *testing.T) {
	eachLateCase(t, func(t *testing.T, surface, ledger string) {
		l := waitForCosts(t, newManagedTestGateway(t, managedOptIn()), ledger)
		l.ledger.SetMicros("org-m", auth.USDToMicros(5))
		l.send(surface, atHoldStreamBody(surface), nil)
		spent, _ := settledAccount(t, l.managedTestGateway)
		if l.after(time.Hour); spent <= 0 || l.lookups() != 0 {
			t.Errorf("spent %d, %d lookups", spent, l.lookups())
		}
	})
}

// A provider whose key was changed while the call waits is not asked, and neither the
// log nor the call has a key.
func TestKeyChangedWhileACallWaits(t *testing.T) {
	var logs lockedAsyncLogBuffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(previous)
	other := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{configure: changeManagedKey})
	for name, registry := range map[string]*providers.Registry{"changed": other.srv.handlers.registry, "removed": {}} {
		t.Run(name, func(t *testing.T) {
			l := waitForCosts(t, newManagedTestGateway(t, managedOptIn()), "memory")
			store := &finalcosttest.Store{}
			l.askWith(store, registry)
			l.ledger.SetMicros("org-m", auth.USDToMicros(5))
			l.told["gen-1"] = 0.002
			stopStream(l.managedTestGateway, managedSurfaces[0], limitModel, 32_000, "gen-1", "gen-1")
			raw, err := json.Marshal(store.Waiting())
			if err != nil || len(store.Waiting()) != 1 || strings.Contains(string(raw), "fagi-") || strings.Contains(string(raw), "partial answer") {
				t.Errorf("the waiting call: %s, %v", raw, err)
			}
			for range 5 {
				l.after(20 * time.Second)
			}
			if l.expect(t, "after the longest wait", holdAt(4_096), false); l.lookups() != 0 {
				t.Errorf("%d lookups with another key", l.lookups())
			}
		})
	}
	if text := logs.String(); strings.Contains(text, "fagi-openrouter-key") || strings.Contains(text, "another-key") || strings.Contains(text, "partial answer") {
		t.Error("the log has a key or a text")
	}
}

// With a balance that covers no call in full, one stopped stream that waits is in
// nobody's way. The next call after a second one is refused until the first is settled.
func TestStoppedStreamsOnASmallBalance(t *testing.T) {
	for _, ledger := range lateLedgers {
		t.Run(ledger, func(t *testing.T) {
			g := newUncoveredGateway(t, nil)
			l := waitForCosts(t, g.managedTestGateway, ledger)
			g.serve()
			g.ledger.SetMicros("org-m", 200_000)
			store := &countedStore{Store: l.store}
			l.askWith(store, g.srv.handlers.registry)
			var saved int64
			stop := func(id string) {
				t.Helper()
				up := lateCostUpstream(id, id, waitForTheEnd)
				g.managed.streamWith.Store(&up)
				g.sendUntil(true, "partial answer", nil)
				g.managed.streamWith.Store(nil)
				saved++
				for deadline := time.Now().Add(5 * time.Second); store.saved.Load() < saved; time.Sleep(5 * time.Millisecond) {
					if time.Now().After(deadline) {
						t.Fatal("the stopped stream does not wait")
					}
				}
			}
			next := func(want int, why string) {
				t.Helper()
				status, answer := g.sendBody(context.Background(), fileBody(true), nil)
				if status != want || (want == http.StatusPaymentRequired && !strings.Contains(answer, "agentcc_in_flight")) {
					t.Fatalf("%s: HTTP %d %s", why, status, answer)
				}
			}
			stop("gen-1")
			next(http.StatusOK, "beside one that waits")
			stop("gen-2")
			next(http.StatusPaymentRequired, "beside two that wait")
			l.told["gen-1"] = 0.001
			l.after(2 * time.Second)
			l.after(8 * time.Second)
			next(http.StatusOK, "when the first is settled")
		})
	}
}

// Without a final cost a stopped stream never costs more than its hold. The balance
// covers the tokens of this one, but not the fee of its search.
func TestStoppedStreamNeverCostsMoreThanItsHold(t *testing.T) {
	eachLateCase(t, func(t *testing.T, surface, ledger string) {
		l := waitForCosts(t, newFeeGateway(t, 0), ledger)
		hold := billing.WithMarkup(8*3e-6+1_000*15e-6, 500)
		l.ledger.SetMicros("org-m", hold+1_000)
		before := l.account(t, "org-m").SpentMicros
		stopStream(l.managedTestGateway, surface, "perplexity/sonar-pro", 1_000, "gen-1", "gen-1")
		if a := l.account(t, "org-m"); a.HeldMicros != hold || a.SpentMicros != before {
			t.Fatalf("held %d, spent %d; want a hold of %d", a.HeldMicros, a.SpentMicros-before, hold)
		}
		for range 5 {
			l.after(20 * time.Second)
		}
		l.expect(t, "after the longest wait", before+hold, false)
	})
}

// A gateway that stops while a stream runs and its worker asks for a cost gives the
// lookup up. The stream is charged at once and the waiting call by the next gateway.
func TestShutdownWhileAStreamRunsAndACallWaits(t *testing.T) {
	for _, ledger := range lateLedgers {
		t.Run(ledger, func(t *testing.T) {
			g := newManagedTestGateway(t, managedOptIn())
			l := waitForCosts(t, g, ledger)
			g.ledger.SetMicros("org-m", auth.USDToMicros(5))
			stopStream(g, managedSurfaces[0], limitModel, 32_000, "gen-1", "gen-1")
			l.expect(t, "at the stop", 0, true)

			asked, gaveUp := make(chan struct{}), make(chan error, 1)
			g.credits.SetLateCosts(creditsplugin.LateCosts{
				Store: l.store, Limits: finalcost.Limits{Pending: 10, PendingPerOrg: 10}, Lookups: lateLookups, Now: l.now,
				Cost: func(ctx context.Context, _ finalcost.Record) (int64, error) {
					close(asked)
					<-ctx.Done()
					gaveUp <- ctx.Err()
					return 0, ctx.Err()
				},
			})
			l.mu.Lock()
			l.clock = l.clock.Add(2 * time.Second)
			l.mu.Unlock()
			lifetime, stop := context.WithCancel(context.Background())
			defer stop()
			g.credits.StartLateCosts(lifetime)
			<-asked

			_, dispatched := atHoldHangingUpstream(g, g.managed, true)
			g.srv.shutdownCancelGrace = 200 * time.Millisecond
			ln, err := net.Listen("tcp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			go func() { _ = g.srv.httpServer.Serve(ln) }()
			u := &uncoveredGateway{managedTestGateway: g, t: t, url: "http://" + ln.Addr().String()}
			ended := make(chan struct{})
			go func() {
				defer close(ended)
				u.sendBody(context.Background(), atHoldStreamBody(managedSurfaces[0]), nil)
			}()
			<-dispatched
			stop()
			limited, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
			defer cancel()
			_ = g.srv.Shutdown(limited)
			g.credits.Drain(context.Background())
			<-ended
			if err := <-gaveUp; !errors.Is(err, context.Canceled) {
				t.Errorf("the lookup ended with %v, want it given up", err)
			}
			running := g.account(t, "org-m").SpentMicros
			if records := l.records(t); running <= 0 || len(records) != 1 {
				t.Fatalf("spent %d with %d records, want the stream that ran", running, len(records))
			}

			l.askWith(l.store, g.srv.handlers.registry)
			l.told["gen-1"] = 0.002
			l.after(2 * time.Second)
			l.after(8 * time.Second)
			l.expect(t, "on the next gateway", running+2_100, false)
			if records := l.records(t); len(records) != 2 {
				t.Errorf("%d records, want 2", len(records))
			}
		})
	}
}

// countedStore counts the calls that were saved.
type countedStore struct {
	finalcost.Store
	saved atomic.Int64
}

func (s *countedStore) Save(ctx context.Context, rec finalcost.Record, due time.Time, limits finalcost.Limits) error {
	err := s.Store.Save(ctx, rec, due, limits)
	if err == nil {
		s.saved.Add(1)
	}
	return err
}

func changeManagedKey(cfg *config.Config) {
	pc := cfg.Providers["openrouter"]
	pc.APIKey = "another-key"
	cfg.Providers["openrouter"] = pc
}
