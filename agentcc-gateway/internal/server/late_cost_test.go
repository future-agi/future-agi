package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"reflect"
	"strconv"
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
		g.srv.managed.Ledger, g.srv.handlers.orgLedger = g.ledger, g.ledger // a fallback asks there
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
	l.credits.SetLateCosts(l.settings(store, registry, bookers...))
}

func (l *lateCosts) settings(store finalcost.Store, registry *providers.Registry, bookers ...finalcost.Booker) creditsplugin.LateCosts {
	var marks finalcost.Marks
	if l.redis != nil {
		marks = redisstate.NewCallMarkStore(l.redis, l.prefix)
	}
	return creditsplugin.LateCosts{
		Marks: marks, Price: l.managedTestGateway.cost.FinalizeRequest,
		Store: store, Limits: finalcost.Limits{Pending: 10, PendingPerOrg: 10}, Lookups: lateLookups, Bookers: bookers, Now: l.now,
		Payer: l.srv.handlers.LateCostPayer, Log: l.srv.handlers.LogLateCost,
		Cost: func(ctx context.Context, rec finalcost.Record) (int64, error) {
			return registry.GenerationCost(ctx, rec.Provider, models.CostLookup{GenerationID: rec.GenerationID, Credential: rec.Credential})
		},
	}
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
// go-redis does when the first one is lost. With an err, it sends it once and answers err.
func (l *lateCosts) sendSettlementTwice(err error) {
	l.ledger = creditsplugin.NewOrgLedger(&twiceLedger{Ledger: l.ledger.Ledger(), err: err})
	l.credits.SetOrgLedger(l.ledger, true)
}

// takenOver is a store in which the first worker is gone when it has settled a call: the
// call stays, and another worker settles it again.
type takenOver struct {
	finalcost.Store
	ends int
}

func (s *takenOver) End(ctx context.Context, c *finalcost.Claim) error {
	if s.ends++; s.ends == 1 {
		return errors.New("gone")
	}
	return s.Store.End(ctx, c)
}

type twiceLedger struct {
	billing.Ledger
	sent atomic.Bool
	err  error
}

func (t *twiceLedger) Settle(ctx context.Context, org, hold string, rec billing.Settlement) (billing.SettleResult, error) {
	res, err := t.Ledger.Settle(ctx, org, hold, rec)
	if err == nil && t.sent.CompareAndSwap(false, true) {
		if t.err != nil {
			return billing.SettleResult{}, t.err
		}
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
		l.sendSettlementTwice(nil)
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

// The provider refuses the key for a moment. It is asked again and the call costs what it
// then tells.
func TestRefusedLookupIsAskedAgain(t *testing.T) {
	for _, status := range []int{http.StatusUnauthorized, http.StatusForbidden} {
		t.Run(strconv.Itoa(status), func(t *testing.T) {
			eachLateCase(t, func(t *testing.T, surface, ledger string) {
				l := waitForCosts(t, newManagedTestGateway(t, managedOptIn()), ledger)
				l.ledger.SetMicros("org-m", auth.USDToMicros(5))
				l.status, l.told["gen-1"] = status, 0.002
				stopStream(l.managedTestGateway, surface, limitModel, 32_000, "gen-1", "gen-1")
				l.after(2 * time.Second)
				if l.expect(t, "after the refusal", 0, true); l.lookups() != 1 {
					t.Fatalf("%d lookups, want 1", l.lookups())
				}
				l.status = 0
				l.after(8 * time.Second)
				l.after(5 * time.Second)
				if l.expect(t, "at the final cost", 2_100, false); l.lookups() != 3 {
					t.Errorf("%d lookups, want 3", l.lookups())
				}
			})
		})
	}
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
		"stopped, no cost":        {true, 0, nil, 3},
		"stopped, a cost of 0":    {true, 0, map[string]float64{"gen-1": 0}, 3},
		"stopped, 401":            {true, http.StatusUnauthorized, nil, 3},
		"stopped, 403":            {true, http.StatusForbidden, nil, 3},
		"stopped, 400":            {true, http.StatusBadRequest, nil, 1}, // no later lookup can tell it
		"broken off, a cost of 0": {false, 0, map[string]float64{"gen-1": 0}, 3},
		"broken off, 403":         {false, http.StatusForbidden, nil, 3},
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
				want := holdAt(4_096)
				if !tc.stopped {
					plain := newManagedTestGateway(t, managedOptIn())
					send(plain)
					if want, _ = settledAccount(t, plain); want <= 0 {
						t.Fatalf("without a wait it costs %d", want)
					}
				}

				l := waitForCosts(t, newManagedTestGateway(t, managedOptIn()), ledger)
				l.status, l.told = tc.status, tc.costs
				send(l.managedTestGateway)
				l.expect(t, "at the end of the stream", 0, true)
				l.after(2 * time.Second)
				l.after(8 * time.Second)
				l.after(49 * time.Second)
				if tc.lookups == len(lateLookups) {
					l.expect(t, "a second before the last lookup", 0, true)
				}
				l.after(time.Second)
				l.expect(t, "after the last lookup", want, false)
				if n := l.lookups(); n != tc.lookups || len(l.records(t)) != 1 {
					t.Errorf("%d lookups, %d records", n, len(l.records(t)))
				}
			})
		})
	}
}

// A stopped stream that does not wait is charged like the same stream from a provider that
// gives no generation ID: its text, on credits, on the budget of its key and for every
// later plugin. Only when too many calls of its own organization wait is it charged the
// estimate.
func TestStoppedStreamThatDoesNotWait(t *testing.T) {
	fill := func(t *testing.T, l *lateCosts, limits finalcost.Limits, orgs ...string) {
		t.Helper()
		for i, org := range orgs {
			rec := finalcost.Record{OrgID: org, HoldID: fmt.Sprintf("waits-%d", i), EndedAt: l.now()}
			if err := l.store.Save(context.Background(), rec, l.now().Add(time.Hour), limits); err != nil {
				t.Fatal(err)
			}
		}
	}
	const ownLimit = "the organization has as many as may"
	for name, change := range map[string]func(*testing.T, *lateCosts, *creditsplugin.LateCosts){
		"no Redis":   nil,
		"no lookups": func(_ *testing.T, _ *lateCosts, s *creditsplugin.LateCosts) { s.Lookups = nil },
		"others fill the queue": func(t *testing.T, l *lateCosts, s *creditsplugin.LateCosts) {
			s.Limits = finalcost.Limits{Pending: 2, PendingPerOrg: 2}
			fill(t, l, s.Limits, "org-a", "org-m")
		},
		ownLimit: func(t *testing.T, l *lateCosts, s *creditsplugin.LateCosts) {
			s.Limits = finalcost.Limits{Pending: 10, PendingPerOrg: 2}
			fill(t, l, s.Limits, "org-m", "org-m")
		},
		ownLimit + " and nobody can wait": func(t *testing.T, l *lateCosts, s *creditsplugin.LateCosts) {
			s.Limits = finalcost.Limits{Pending: 3, PendingPerOrg: 2}
			fill(t, l, s.Limits, "org-m", "org-m", "org-a")
		},
		"the save fails": func(_ *testing.T, _ *lateCosts, s *creditsplugin.LateCosts) {
			s.Store = &finalcosttest.Store{Fail: func(string) error { return errors.New("down") }}
		},
		"a damaged booking": func(_ *testing.T, _ *lateCosts, s *creditsplugin.LateCosts) {
			s.Bookers = append(s.Bookers, brokenBooker{})
		},
	} {
		for _, surface := range managedSurfaces {
			t.Run(name+surface, func(t *testing.T) {
				run := func(id string, change func(*testing.T, *lateCosts, *creditsplugin.LateCosts)) stoppedOutcome {
					probe := &attemptsAtHoldProbe{}
					g, spent, keyBudget := newKeyBudgetGatewayWith(t, "1.00", probe)
					l := &lateCosts{managedTestGateway: g}
					if change != nil {
						l = waitForCosts(t, g, "redis", keyBudget)
						settings := l.settings(l.store, g.srv.handlers.registry, keyBudget)
						change(t, l, &settings)
						g.credits.SetLateCosts(settings)
					}
					g.ledger.SetMicros("org-m", auth.USDToMicros(5))
					stopStream(g, surface, limitModel, 32_000, id, "gen-1")
					return stoppedOutcomeOf(t, l, probe, spent)
				}
				got, want := run("gen-1", change), run("", nil)
				if want.Spent != 59 { // 8 input and 4 output tokens, plus 5%
					t.Fatalf("without a generation ID: %+v", want)
				}
				if strings.HasPrefix(name, ownLimit) {
					want = want.at(holdAt(4_096))
				}
				if !reflect.DeepEqual(got, want) {
					t.Errorf("%+v\nwant %+v", got, want)
				}
			})
		}
	}
}

type brokenBooker struct{}

func (brokenBooker) Name() string { return "broken" }
func (brokenBooker) Booking(*models.RequestContext) (json.RawMessage, error) {
	return nil, errors.New("damaged")
}
func (brokenBooker) Keep(context.Context, json.RawMessage, time.Duration) error       { return nil }
func (brokenBooker) Book(context.Context, string, bool, json.RawMessage, int64) error { return nil }

// stoppedOutcome is what a stopped stream cost, without what differs between two calls.
type stoppedOutcome struct {
	Spent, Held, KeyBudget, Billed         int64
	CostSource, MetaSource, UsageEstimated string
	Record                                 map[string]any
	Attempts                               []stoppedAttempt
}

// at is o with the estimate billed as its charge.
func (o stoppedOutcome) at(billed int64) stoppedOutcome {
	upstream, source := billed*100/105, models.CostSourceCatalogMax
	o.Spent, o.KeyBudget, o.Billed, o.CostSource, o.MetaSource = billed, billed, billed, string(source), string(source)
	o.Attempts = []stoppedAttempt{{billed, upstream, upstream, source, true, true}}
	summary := o.Record["attempts"].([]billing.AttemptSummary)
	summary[0].BilledMicros, summary[0].UpstreamMicros = billed, upstream
	for k, v := range map[string]int64{"billed_micros": billed, "upstream_micros": upstream, "landed_micros": upstream, "markup_micros": billed - upstream} {
		o.Record[k] = strconv.FormatInt(v, 10)
	}
	o.Record["cost_source"] = string(source)
	return o
}

type stoppedAttempt struct {
	Billed, Upstream, Landed int64
	Source                   models.CostSource
	Billable, Estimated      bool
}

func stoppedOutcomeOf(t *testing.T, l *lateCosts, probe *attemptsAtHoldProbe, keyBudget func() int64) stoppedOutcome {
	t.Helper()
	spent, held := settledAccount(t, l.managedTestGateway)
	records, seen := l.records(t), probe.only(t)
	if len(records) != 1 {
		t.Fatalf("%d records", len(records))
	}
	record := records[0]
	for _, k := range []string{"request_id", "generation_id", "ts_ms"} {
		delete(record, k)
	}
	var attempts []billing.AttemptSummary
	if err := json.Unmarshal([]byte(record["attempts"].(string)), &attempts); err != nil {
		t.Fatal(err)
	}
	for i := range attempts {
		attempts[i].AttemptID = ""
	}
	record["attempts"] = attempts
	o := stoppedOutcome{Spent: spent, Held: held, KeyBudget: keyBudget(), Billed: seen.billed, Record: record,
		CostSource: seen.costSource, MetaSource: seen.metaCostSource, UsageEstimated: seen.usageEstimated}
	for _, a := range seen.attempts {
		o.Attempts = append(o.Attempts, stoppedAttempt{a.BilledCostMicros, a.UpstreamCostMicros, a.LandedCostMicros, a.CostSource, a.Billable, a.UsageEstimated})
	}
	return o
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

// A stream on credits that breaks while its cost is not known gives no amount. It says
// that it was charged when that is sure. One that does not wait gives what was charged.
func TestBrokenStreamThatWaitsGivesNoAmount(t *testing.T) {
	cut := func(w http.ResponseWriter, _ *http.Request, _ string) { cutConnection(w) }
	empty := func(w http.ResponseWriter, _ *http.Request, model string) {
		fmt.Fprintf(w, `data: {"id":"gen-1","object":"chat.completion.chunk","model":%q,"choices":[{"index":0,"delta":{"role":"assistant","content":""}}]}`+"\n\n", model)
		cutConnection(w)
	}
	for name, tc := range map[string]struct {
		text    string // the id of its chunk
		end     func(http.ResponseWriter, *http.Request, string)
		timeout string
	}{
		"a cut after words":         {"gen-1", cut, ""},
		"a cut after an empty part": {"", empty, ""},
		"a cut before any part":     {"", cut, ""},
		"the deadline after words":  {"gen-1", waitForTheEnd, "300"},
		"the deadline before words": {"", waitForTheEnd, "300"},
	} {
		for _, api := range []string{"chat", "messages"} {
			for _, mode := range []string{"waits", "no lookups", "at its limit"} {
				t.Run(name+"/"+api+"/"+mode, func(t *testing.T) {
					l := waitForCosts(t, newManagedTestGateway(t, managedOptIn()), "memory")
					s := l.settings(l.store, l.srv.handlers.registry)
					switch mode {
					case "no lookups":
						s.Lookups = nil
					case "at its limit":
						s.Limits.PendingPerOrg = 0
					}
					l.credits.SetLateCosts(s)
					l.ledger.SetMicros("org-m", auth.USDToMicros(5))
					l.told["gen-1"] = 0.002
					up := lateCostUpstream("gen-1", tc.text, tc.end)
					l.managed.streamWith.Store(&up)
					headers := map[string]string{"Authorization": "Bearer " + managedOrgKey, "Content-Type": "application/json", "anthropic-version": "2023-06-01"}
					if tc.timeout != "" {
						headers["x-agentcc-request-timeout"] = tc.timeout
					}
					path, body := chargeRequest(api, limitModel, true)
					w := dxRequest(l.srv, http.MethodPost, path, body, headers)
					a, h := l.account(t, "org-m"), w.Header()
					if waits := a.HeldMicros > 0; waits != (mode == "waits") {
						t.Fatalf("the call waits: %v; HTTP %d: %s", waits, w.Code, w.Body)
					}
					if w.Code == http.StatusOK {
						if said := lastFrame(t, w.Body.String()); said["charged"] != true {
							t.Errorf("the last event says %v", said)
						}
						return
					}
					known, amount := "true", fmt.Sprintf("%.6f", float64(a.SpentMicros)/1e6)
					if mode == "waits" {
						known, amount = "false", ""
					}
					if h.Get("x-agentcc-charge-known") != known || h.Get("x-agentcc-charge-billable") != "true" || h.Get("x-agentcc-charge") != amount {
						t.Errorf("HTTP %d says known %q, billable %q, charge %q; want %q, true, %q", w.Code, h.Get("x-agentcc-charge-known"), h.Get("x-agentcc-charge-billable"), h.Get("x-agentcc-charge"), known, amount)
					}
				})
			}
		}
	}
}

// A budget refuses a dear fallback after its hold was taken. The hold is given back, and
// the stream that is sent in its place costs what it does without that fallback.
func TestStoppedStreamAfterASkippedFallback(t *testing.T) {
	const dear, dearHold = "openai/gpt-6-sol", 840_000 // 32,000 tokens at $25, plus 5%
	eachLateCase(t, func(t *testing.T, surface, ledger string) {
		g := newLimitGateway(t, ownKeyConfig(map[string][]string{limitCheapModel: {dear, limitModel}}), &refuseBudgetPlugin{refuseModel: dear})
		g.managed.failFor.Store(limitCheapModel, http.StatusServiceUnavailable)
		l := waitForCosts(t, g, ledger)
		g.ledger.SetMicros("org-m", auth.USDToMicros(5))
		stopStream(g, surface, limitCheapModel, 32_000, "gen-1", "gen-1")
		l.expect(t, "at the stop", 0, true)
		if held := g.account(t, "org-m").HeldMicros; held >= dearHold {
			t.Errorf("held %d while the call waits, with the hold of the fallback that was not sent", held)
		}
		for range 5 {
			l.after(20 * time.Second)
		}
		l.expect(t, "without a cost", holdAt(4_096), false)
	})
}
