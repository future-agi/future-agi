package finalcost

import (
	"context"
	"errors"
	"log/slog"
	"slices"
	"strconv"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/inclusive"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

// queue is a Store in memory with the order and the leases of the one in Redis.
type queue struct {
	mu    sync.Mutex
	calls map[string]*Claim
	due   map[string]time.Time
	next  int

	paused map[string]time.Time
}

func (q *queue) Save(_ context.Context, rec Record, due time.Time, _ Limits) error {
	q.mu.Lock()
	defer q.mu.Unlock()
	q.calls[rec.HoldID], q.due[rec.HoldID] = &Claim{Record: rec}, due
	return nil
}

func (q *queue) Claim(_ context.Context, now, leaseEnd time.Time) (*Claim, error) {
	q.mu.Lock()
	defer q.mu.Unlock()
	first := ""
	for id, due := range q.due {
		if !due.After(now) && (first == "" || due.Before(q.due[first])) {
			first = id
		}
	}
	if first == "" {
		return nil, nil
	}
	q.next++
	c := *q.calls[first]
	c.Token = strconv.Itoa(q.next)
	c.PausedUntil = q.paused[c.Provider]
	q.calls[first].Token, q.due[first] = c.Token, leaseEnd
	return &c, nil
}

func (q *queue) Update(_ context.Context, c *Claim, due time.Time) error {
	q.mu.Lock()
	defer q.mu.Unlock()
	if held := q.calls[c.HoldID]; held == nil || held.Token != c.Token {
		return ErrLost
	}
	kept := *c
	q.calls[c.HoldID], q.due[c.HoldID] = &kept, due
	return nil
}

func (q *queue) Pause(_ context.Context, provider string, until time.Time) error {
	q.mu.Lock()
	defer q.mu.Unlock()
	if q.paused == nil {
		q.paused = map[string]time.Time{}
	}
	if until.After(q.paused[provider]) {
		q.paused[provider] = until
	}
	return nil
}

func (q *queue) End(_ context.Context, c *Claim) error {
	q.mu.Lock()
	defer q.mu.Unlock()
	if held := q.calls[c.HoldID]; held == nil || held.Token != c.Token {
		return ErrLost
	}
	delete(q.calls, c.HoldID)
	delete(q.due, c.HoldID)
	return nil
}

// As many calls as may wait by default all stop at once, and one replica settles
// them with a provider that needs 300 ms for an answer.
func TestFullQueueStillGetsTheFinalCosts(t *testing.T) {
	const calls, answer = 2000, 300 * time.Millisecond
	defaults := config.DefaultConfig().Managed.StoppedStreams
	if defaults.MaxPending != calls {
		t.Fatalf("the default is %d calls: test that many", defaults.MaxPending)
	}
	for name, tc := range map[string]struct {
		known time.Duration // after the stop
		worst time.Duration // until every call is settled
	}{
		"costs known at once":        {0, 3 * time.Minute},
		"costs known after a minute": {time.Minute, 5 * time.Minute},
		"costs known at the end":     {9*time.Minute + 50*time.Second, 14 * time.Minute},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				stopped := time.Now()
				var mu sync.Mutex
				var waits []time.Duration
				lookups, final := 0, 0
				ctx, stop := context.WithCancel(t.Context())
				defer stop()
				q := &queue{calls: map[string]*Claim{}, due: map[string]time.Time{}}
				for i := range calls {
					_ = q.Save(ctx, Record{HoldID: strconv.Itoa(i), EndedAt: stopped}, stopped.Add(defaults.CostLookups[0]), Limits{})
				}
				w := &Worker{
					Store: q, Lookups: defaults.CostLookups, MaxLookups: defaults.MaxLookups,
					Cost: func(context.Context, Record) (int64, error) {
						mu.Lock()
						lookups++
						mu.Unlock()
						time.Sleep(answer)
						if time.Since(stopped) < tc.known {
							return 0, errors.New("not yet")
						}
						return 90, nil
					},
					AtCost: func(_ Record, micros int64) billing.Settlement { return billing.Settlement{BilledMicros: micros} },
					Settle: func(_ context.Context, rec Record) error {
						mu.Lock()
						defer mu.Unlock()
						waits = append(waits, time.Since(stopped))
						if rec.Decided.BilledMicros == 90 {
							final++
						}
						if len(waits) == calls {
							stop()
						}
						return nil
					},
				}
				w.Run(ctx)
				slices.Sort(waits)
				t.Logf("%d of %d at the final cost after %d lookups; waits: median %s, longest %s",
					final, calls, lookups, waits[calls/2].Round(time.Second), waits[calls-1].Round(time.Second))
				if final != calls || waits[calls-1] > tc.worst {
					t.Errorf("want all at the final cost within %s", tc.worst)
				}
			})
		})
	}
}

// One organization keeps as many calls waiting as it may. The calls of another one
// still end soon after their cost is known.
func TestOneOrganizationDoesNotDelayAnother(t *testing.T) {
	defaults := config.DefaultConfig().Managed.StoppedStreams
	synctest.Test(t, func(t *testing.T) {
		const known, minutes = time.Minute, 10
		ctx, stop := context.WithTimeout(t.Context(), (minutes+3)*time.Minute)
		defer stop()
		q := &queue{calls: map[string]*Claim{}, due: map[string]time.Time{}}
		var mu sync.Mutex
		full, saved, settled := 0, 0, 0
		var longest time.Duration
		save := func(org string) { // with mu
			saved++
			_ = q.Save(ctx, Record{OrgID: org, HoldID: strconv.Itoa(saved), EndedAt: time.Now()}, time.Now().Add(defaults.CostLookups[0]), Limits{})
		}
		w := &Worker{
			Store: q, Lookups: defaults.CostLookups, MaxLookups: defaults.MaxLookups,
			Cost: func(_ context.Context, rec Record) (int64, error) {
				time.Sleep(300 * time.Millisecond)
				if time.Since(rec.EndedAt) < known {
					return 0, errors.New("not yet")
				}
				return 90, nil
			},
			AtCost: func(_ Record, micros int64) billing.Settlement { return billing.Settlement{BilledMicros: micros} },
			Settle: func(_ context.Context, rec Record) error {
				mu.Lock()
				defer mu.Unlock()
				if rec.OrgID == "full" {
					full--
					return nil
				}
				settled, longest = settled+1, max(longest, time.Since(rec.EndedAt))
				return nil
			},
		}
		var running sync.WaitGroup
		running.Go(func() { w.Run(ctx) })
		for range minutes * 60 {
			mu.Lock()
			for ; full < defaults.MaxPendingPerOrg; full++ {
				save("full")
			}
			save("other")
			mu.Unlock()
			time.Sleep(time.Second)
		}
		running.Wait()
		if settled != minutes*60 || longest > known+time.Minute {
			t.Errorf("%d calls of the other organization ended within %s, want %d within %s", settled, longest, minutes*60, known+time.Minute)
		}
		t.Logf("longest wait %s", longest.Round(time.Second))
	})
}

// A provider that allows 10 lookups per second for a key, and three replicas with a
// full queue: every call still ends at its final cost.
func TestFullQueueBelowTheProvidersLimit(t *testing.T) {
	const calls, allowed, replicas = 2000, 10, 3
	defaults := config.DefaultConfig().Managed.StoppedStreams
	for name, tc := range map[string]struct {
		known      time.Duration
		retryAfter time.Duration
	}{
		"without Retry-After":   {0, 0},
		"with Retry-After":      {0, time.Second},
		"with a long one":       {0, 30 * time.Second},
		"known after a minute":  {time.Minute, 0},
		"known after 9 minutes": {9 * time.Minute, 0},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				stopped := time.Now()
				var mu sync.Mutex
				var waits []time.Duration
				perSecond := map[int64]int{}
				lookups, refused, final := 0, 0, 0
				ctx, stop := context.WithCancel(t.Context())
				defer stop()
				q := &queue{calls: map[string]*Claim{}, due: map[string]time.Time{}}
				for i := range calls {
					_ = q.Save(ctx, Record{HoldID: strconv.Itoa(i), EndedAt: stopped}, stopped.Add(defaults.CostLookups[0]), Limits{})
				}
				var running sync.WaitGroup
				for range replicas {
					w := &Worker{
						Store: q, Lookups: defaults.CostLookups, MaxLookups: defaults.MaxLookups,
						Cost: func(context.Context, Record) (int64, error) {
							mu.Lock()
							lookups++
							second := int64(time.Since(stopped) / time.Second)
							perSecond[second]++
							over := perSecond[second] > allowed
							if over {
								refused++
							}
							mu.Unlock()
							if over {
								time.Sleep(50 * time.Millisecond)
								return 0, inclusive.TooManyLookupsError{RetryAfter: tc.retryAfter}
							}
							time.Sleep(300 * time.Millisecond)
							if time.Since(stopped) < tc.known {
								return 0, errors.New("not yet")
							}
							return 90, nil
						},
						AtCost: func(_ Record, micros int64) billing.Settlement { return billing.Settlement{BilledMicros: micros} },
						Settle: func(_ context.Context, rec Record) error {
							mu.Lock()
							defer mu.Unlock()
							waits = append(waits, time.Since(stopped))
							if rec.Decided.BilledMicros == 90 {
								final++
							}
							if len(waits) == calls {
								stop()
							}
							return nil
						},
					}
					running.Go(func() { w.Run(ctx) })
				}
				running.Wait()
				slices.Sort(waits)
				t.Logf("%d of %d at the final cost after %d lookups, %d of them refused; waits: median %s, longest %s",
					final, calls, lookups, refused, waits[calls/2].Round(time.Second), waits[calls-1].Round(time.Second))
				if final != calls {
					t.Error("a call took the fallback because the provider refused lookups")
				}
				if refused*10 > lookups {
					t.Error("more than a tenth of the lookups were refused")
				}
			})
		})
	}
}

// counting is a queue that counts its claims and fails them while down.
type counting struct {
	queue
	down   atomic.Bool
	claims atomic.Int64
}

func (c *counting) Claim(ctx context.Context, now, leaseEnd time.Time) (*Claim, error) {
	c.claims.Add(1)
	if c.down.Load() {
		return nil, errors.New("redis: connection refused")
	}
	return c.queue.Claim(ctx, now, leaseEnd)
}

// lines counts what a log handler writes.
type lines struct{ atomic.Int64 }

func (l *lines) Write(p []byte) (int, error) {
	l.Add(1)
	return len(p), nil
}

// A gateway with nothing to do asks the store about once a second, whatever MaxLookups
// is. While the store is away it asks as often and logs that once a minute.
func TestIdleWorkerIsQuiet(t *testing.T) {
	for name, down := range map[string]bool{"idle": false, "the store is away": true} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				var warnings lines
				previous := slog.Default()
				slog.SetDefault(slog.New(slog.NewTextHandler(&warnings, &slog.HandlerOptions{Level: slog.LevelWarn})))
				defer slog.SetDefault(previous)
				store := &counting{}
				store.down.Store(down)
				ctx, stop := context.WithTimeout(t.Context(), 5*time.Minute-time.Second)
				defer stop()
				w := &Worker{Store: store, MaxLookups: 16, Lookups: []time.Duration{time.Second}}
				var running sync.WaitGroup
				running.Go(func() { w.Run(ctx) })
				time.Sleep(5 * time.Second)
				first := warnings.Load()
				running.Wait()
				all, want, wantAll := warnings.Load(), int64(0), int64(0)
				if down {
					want, wantAll = 1, 5
				}
				if first != want || all > wantAll || all < wantAll-1 {
					t.Errorf("%d warnings in 5 seconds and %d in 5 minutes, want %d and about %d", first, all, want, wantAll)
				}
				if n := store.claims.Load(); n < 200 || n > 450 {
					t.Errorf("%d claims in 5 minutes, want about 300", n)
				}
			})
		})
	}
}

// With many calls due, MaxLookups of them are worked on at the same time and none is
// claimed that has to wait for a place. A gateway that stops claims no more.
func TestWorkerClaimsOnlyForAFreePlace(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const places = 16
		ctx, stop := context.WithCancel(t.Context())
		store := &counting{queue: queue{calls: map[string]*Claim{}, due: map[string]time.Time{}}}
		for i := range 200 {
			_ = store.Save(ctx, Record{HoldID: strconv.Itoa(i), EndedAt: time.Now()}, time.Now(), Limits{})
		}
		var asked atomic.Int64
		w := &Worker{
			Store: store, MaxLookups: places, Lookups: []time.Duration{time.Minute},
			Cost: func(context.Context, Record) (int64, error) {
				asked.Add(1)
				time.Sleep(5 * time.Second)
				return 90, nil
			},
			AtCost: func(_ Record, micros int64) billing.Settlement { return billing.Settlement{BilledMicros: micros} },
			Settle: func(context.Context, Record) error { return nil },
		}
		var running sync.WaitGroup
		running.Go(func() { w.Run(ctx) })
		for round := range int64(3) {
			time.Sleep(4 * time.Second)
			synctest.Wait()
			if a, c := asked.Load(), store.claims.Load(); a != (round+1)*places || c != a {
				t.Errorf("round %d: %d calls claimed and %d asked for, want %d", round, c, a, (round+1)*places)
			}
			time.Sleep(time.Second + time.Millisecond)
		}
		before := store.claims.Load()
		stop()
		running.Wait()
		if got := store.claims.Load(); got != before {
			t.Errorf("%d claims after the stop", got-before)
		}
	})
}

// One replica is told to wait. The others wait too, whatever
// the key, but not at another provider.
func TestPauseOfAProviderIsForAllReplicas(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		begin := time.Now()
		ctx, stop := context.WithTimeout(t.Context(), 3*time.Minute)
		defer stop()
		q := &queue{calls: map[string]*Claim{}, due: map[string]time.Time{}}
		for i := range 20 {
			provider := []string{"busy", "free"}[i%2]
			_ = q.Save(ctx, Record{HoldID: strconv.Itoa(i), Provider: provider, Credential: strconv.Itoa(i % 4), EndedAt: begin}, begin.Add(time.Duration(i)*time.Second), Limits{})
		}
		var mu sync.Mutex
		asked := map[string][]time.Duration{}
		var running sync.WaitGroup
		for range 3 {
			w := &Worker{
				Store: q, Lookups: []time.Duration{time.Second, 10 * time.Minute}, MaxLookups: 1,
				Cost: func(_ context.Context, rec Record) (int64, error) {
					mu.Lock()
					defer mu.Unlock()
					asked[rec.Provider] = append(asked[rec.Provider], time.Since(begin))
					if rec.Provider == "busy" && len(asked["busy"]) == 1 {
						return 0, inclusive.TooManyLookupsError{RetryAfter: time.Minute}
					}
					return 90, nil
				},
				AtCost: func(_ Record, micros int64) billing.Settlement { return billing.Settlement{BilledMicros: micros} },
				Settle: func(context.Context, Record) error { return nil },
			}
			running.Go(func() { w.Run(ctx) })
		}
		running.Wait()
		if n := len(asked["busy"]); n != 21 || asked["busy"][1] < time.Minute {
			t.Errorf("%d lookups at the provider that refused at %v, want 21, the second one after a minute", n, asked["busy"])
		}
		if n := len(asked["free"]); n != 20 || asked["free"][n-1] > 30*time.Second {
			t.Errorf("%d lookups at the other provider at %v, want 20 in the first 30 s", n, asked["free"])
		}
	})
}

// The gateway was away for longer than the hold lived, and the organization has spent
// the rest of its balance: the call is still charged, once.
func TestChargedAfterTheHoldEnded(t *testing.T) {
	for name, tc := range map[string]struct {
		cost  int64 // 0 is none
		spent int64
	}{"at the final cost": {90_000, 190_000}, "at the fallback": {0, 147_000}} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				ledger := billing.NewMemoryLedger()
				ctx, stop := context.WithCancel(t.Context())
				defer stop()
				reserve := func(id string, micros int64) {
					t.Helper()
					if res, err := ledger.Reserve(ctx, "org", id, micros, 15*time.Minute, billing.ReserveNew); err != nil || res.Status != billing.ReserveOK {
						t.Fatalf("reserve %s: %+v %v", id, res, err)
					}
				}
				if _, err := ledger.Grant(ctx, "org", billing.GrantPush{GrantedTotalMicros: 100_000, Version: 1}); err != nil {
					t.Fatal(err)
				}
				reserve("req", 47_000)
				q := &queue{calls: map[string]*Claim{}, due: map[string]time.Time{}}
				_ = q.Save(ctx, Record{OrgID: "org", HoldID: "req", EndedAt: time.Now(), Fallback: billing.Settlement{BilledMicros: 47_000}}, time.Now(), Limits{})
				time.Sleep(30 * time.Minute)
				reserve("next", 100_000)
				if _, err := ledger.Settle(ctx, "org", "next", billing.Settlement{BilledMicros: 100_000}); err != nil {
					t.Fatal(err)
				}
				w := &Worker{
					Store: q, Lookups: []time.Duration{time.Second, 10 * time.Minute}, MaxLookups: 1,
					Cost:   func(context.Context, Record) (int64, error) { return tc.cost, nil },
					AtCost: func(_ Record, micros int64) billing.Settlement { return billing.Settlement{BilledMicros: micros} },
					Settle: func(ctx context.Context, rec Record) error {
						for range 2 { // the second one is a worker that does not know of the first
							if _, err := ledger.Settle(ctx, rec.OrgID, rec.HoldID, *rec.Decided); err != nil {
								return err
							}
						}
						stop()
						return nil
					},
				}
				w.Run(ctx)
				if acct, _ := ledger.Account(t.Context(), "org"); acct.SpentMicros != tc.spent || acct.HeldMicros != 0 {
					t.Errorf("account %+v, want %d spent of 100000 and nothing held", acct, tc.spent)
				}
			})
		})
	}
}

// Run returns only when the settlement that a worker began has ended and
// its record is removed. A gateway that stops waits for Run (credits stopLateCosts), so
// a Run that returns early lets the process end in the middle of a settlement.
func TestStopWaitsForTheSettlementInProgress(t *testing.T) {
	store := &queue{calls: map[string]*Claim{}, due: map[string]time.Time{}}
	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	decided := billing.Settlement{BilledMicros: 90}
	_ = store.Save(ctx, Record{HoldID: "1", EndedAt: time.Now(), Decided: &decided}, time.Now(), Limits{})
	began := make(chan struct{})
	var ended atomic.Bool
	w := &Worker{
		Store: store, MaxLookups: 2, Lookups: []time.Duration{time.Minute},
		Settle: func(context.Context, Record) error {
			close(began)
			time.Sleep(300 * time.Millisecond)
			ended.Store(true)
			return nil
		},
	}
	done := make(chan struct{})
	go func() { w.Run(ctx); close(done) }()
	select {
	case <-began:
	case <-time.After(10 * time.Second):
		t.Fatal("the call was not settled")
	}
	stop()
	<-done
	if !ended.Load() {
		t.Error("Run returned while a settlement was in progress")
	}
	store.mu.Lock()
	left := len(store.calls)
	store.mu.Unlock()
	if left != 0 {
		t.Errorf("%d records left after the stop, want the settled call removed", left)
	}
}
