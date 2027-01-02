package budget

import (
	"context"
	"math/rand/v2"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type holdLedger interface {
	RedisBudgetBackend
	budgetpkg.GlobalBudgetHoldBackend
}

// cutLedger is a shared ledger whose answers to a hold or a release a test can
// keep back. cut is asked before each, with how many came before it: noAnswer
// says that the caller hears nothing, and made that the ledger did it anyway.
type cutLedger struct {
	holdLedger
	held func() (micros map[string]int64, open int) // by level

	mu    sync.Mutex
	calls int
	cut   func(call int) (noAnswer, made bool)
}

// set changes cut and counts the calls from here.
func (l *cutLedger) set(cut func(call int) (noAnswer, made bool)) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.calls, l.cut = 0, cut
}

func (l *cutLedger) next() (noAnswer, made bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.calls++
	if l.cut == nil {
		return false, true
	}
	return l.cut(l.calls)
}

func (l *cutLedger) ReserveHold(org, level, key, period, model, holdID string, amount, limit, modelLimit float64, ttl time.Duration, admitLone bool, aliases ...string) (float64, bool, bool) {
	noAnswer, made := l.next()
	total, allowed, ok := -1.0, false, false
	if made {
		total, allowed, ok = l.holdLedger.ReserveHold(org, level, key, period, model, holdID, amount, limit, modelLimit, ttl, admitLone, aliases...)
	}
	if noAnswer {
		return -1, false, false
	}
	return total, allowed, ok
}

func (l *cutLedger) ReleaseHold(org, level, key, period, model, holdID string) bool {
	noAnswer, made := l.next()
	ok := made && l.holdLedger.ReleaseHold(org, level, key, period, model, holdID)
	return ok && !noAnswer
}

// onEachCutLedger runs a test on a ledger in memory and on Redis.
func onEachCutLedger(t *testing.T, run func(t *testing.T, ledger *cutLedger)) {
	t.Run("memory", func(t *testing.T) {
		fake := newFakeSharedHoldBackend()
		run(t, &cutLedger{holdLedger: fake, held: func() (map[string]int64, int) {
			fake.mu.Lock()
			defer fake.mu.Unlock()
			micros, open := map[string]int64{}, 0
			for bucket, holds := range fake.holds {
				for _, usd := range holds {
					micros[strings.Split(bucket, "|")[1]] += models.SpendMicros(usd)
					open++
				}
			}
			return micros, open
		}})
	})
	t.Run("redis", func(t *testing.T) {
		client := crossReplicaRedisClient(t)
		prefix := crossReplicaPrefix(t, client)
		run(t, &cutLedger{holdLedger: redisstate.NewBudgetStore(client, prefix), held: func() (map[string]int64, int) {
			return redisHeld(t, client, prefix)
		}})
	})
}

// redisHeld reads what the ledger under prefix holds: the sums that refuse
// calls, by level, and how many holds are open.
func redisHeld(t *testing.T, client *redisstate.Client, prefix string) (map[string]int64, int) {
	t.Helper()
	micros, open, ctx := map[string]int64{}, 0, context.Background()
	err := client.Do(func(rdb redis.UniversalClient) error {
		keys, err := rdb.Keys(ctx, prefix+"*:held").Result()
		if err != nil {
			return err
		}
		for _, key := range keys {
			total, err := rdb.HGet(ctx, key, "total").Result()
			if err != nil {
				return err
			}
			n, err := strconv.ParseInt(total, 10, 64)
			if err != nil {
				return err
			}
			holds, err := rdb.HLen(ctx, strings.TrimSuffix(key, ":held")+":holds").Result()
			if err != nil {
				return err
			}
			level, _, _ := strings.Cut(strings.TrimPrefix(key, prefix+holdRulesOrg+":"), ":")
			micros[level] += n
			open += int(holds)
		}
		return nil
	})
	if err != nil {
		t.Fatalf("the ledger cannot be read: %v", err)
	}
	return micros, open
}

var fourLevelKeys = [][2]string{{"org", ""}, {"team", "team"}, {"user", "user"}, {"key", holdRulesKey}}

func localHeld(p *Plugin) map[string]int64 {
	hc, held := p.getOrgHierarchy(holdRulesOrg), map[string]int64{}
	for _, l := range fourLevelKeys {
		held[l[0]], _ = hc.getOrCreateCounter(l[0], l[1]).currentHeld("daily", p.clock())
	}
	return held
}

// wantBoth compares what this replica and the shared ledger hold with want, in
// dollars for org, team, user and key.
func wantBoth(t *testing.T, when string, p *Plugin, ledger *cutLedger, local, shared [4]float64) {
	t.Helper()
	here := localHeld(p)
	there, _ := ledger.held()
	for i, l := range fourLevelKeys {
		if here[l[0]] != models.SpendMicros(local[i]) {
			t.Errorf("%s: this replica holds %d micros at the %s level, want $%v", when, here[l[0]], l[0], local[i])
		}
		if there[l[0]] != models.SpendMicros(shared[i]) {
			t.Errorf("%s: the shared ledger holds %d micros at the %s level, want $%v", when, there[l[0]], l[0], shared[i])
		}
	}
}

// eventuallyBoth waits until both hold usd at every level, in open holds there.
func eventuallyBoth(t *testing.T, when string, p *Plugin, ledger *cutLedger, usd float64, open int) {
	t.Helper()
	want := models.SpendMicros(usd)
	settled := func() bool {
		there, n := ledger.held()
		here := localHeld(p)
		for _, l := range fourLevelKeys {
			if here[l[0]] != want || there[l[0]] != want {
				return false
			}
		}
		return n == open
	}
	for until := time.Now().Add(10 * time.Second); !settled(); time.Sleep(20 * time.Millisecond) {
		if time.Now().After(until) {
			there, n := ledger.held()
			t.Fatalf("%s: this replica holds %v and the shared ledger %v in %d holds, want $%v at every level in %d", when, localHeld(p), there, n, usd, open)
		}
	}
}

func fourLevelPlugin(strict bool, ledger *cutLedger) (*Plugin, func() *models.RequestContext) {
	cfg, call := fourLevels()
	cfg.AdmissionEstimate = strict
	p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, cfg))
	p.SetAdmissionEstimator(priceList(map[string]float64{"m": 0.1, "dear": 0.6, "tooDear": 1.5}))
	p.SetRedisBudget(ledger)
	return p, call
}

func wantUnavailable(t *testing.T, err *models.APIError) {
	t.Helper()
	if err == nil || err.Status != 503 || err.Code != "budget_state_unavailable" {
		t.Fatalf("got %+v, want 503 budget_state_unavailable", err)
	}
}

func eachReply(t *testing.T, run func(t *testing.T, made bool)) {
	t.Run("the change never arrived", func(t *testing.T) { run(t, false) })
	t.Run("only the reply was lost", func(t *testing.T) { run(t, true) })
}

// A strict call that moves to a dearer attempt is refused when the ledger does
// not answer for one of its levels, and holds what it held, here and there.
func TestHoldAttemptStrictLedgerFailureKeepsTheHolds(t *testing.T) {
	onEachCutLedger(t, func(t *testing.T, ledger *cutLedger) {
		eachReply(t, func(t *testing.T, made bool) {
			p, call := fourLevelPlugin(true, ledger)
			rc := admit(t, p, call())
			ledger.set(func(n int) (bool, bool) { return n == 2, n != 2 || made })
			wantUnavailable(t, moveTo(p, rc, "dear"))
			first := [4]float64{0.1, 0.1, 0.1, 0.1}
			wantBoth(t, "after the refusal", p, ledger, first, first)

			ledger.set(nil)
			if err := moveTo(p, rc, "dear"); err != nil {
				t.Fatalf("refused though the ledger answers again: %s", err.Message)
			}
			dear := [4]float64{0.6, 0.6, 0.6, 0.6}
			wantBoth(t, "after the move", p, ledger, dear, dear)
			rc.RunFinalizers()
			eventuallyBoth(t, "after the call", p, ledger, 0, 0)
		})
	})
}

// While the ledger cannot be told that a move was taken back it may still hold
// the dearer amount, so this replica holds it too. Both have the first amount
// again once the ledger answers, with no further call.
func TestMoveTheLedgerCannotTakeBackStaysHeld(t *testing.T) {
	onEachCutLedger(t, func(t *testing.T, ledger *cutLedger) {
		eachReply(t, func(t *testing.T, made bool) {
			p, call := fourLevelPlugin(true, ledger)
			rc := admit(t, p, call())
			ledger.set(func(n int) (bool, bool) { return n >= 2, n == 1 || (n == 2 && made) })
			wantUnavailable(t, moveTo(p, rc, "dear"))
			team := 0.1
			if made {
				team = 0.6
			}
			wantBoth(t, "while the ledger is silent", p, ledger, [4]float64{0.6, 0.6, 0.1, 0.1}, [4]float64{0.6, team, 0.1, 0.1})
			wantUnavailable(t, moveTo(p, rc, "dear"))

			ledger.set(nil)
			eventuallyBoth(t, "once it answers", p, ledger, 0.1, 4)
			rc.RunFinalizers()
			eventuallyBoth(t, "after the call", p, ledger, 0, 0)
		})
	})
}

// A move that a later level has no room for is taken back at the levels before
// it, also when the ledger is silent just then. The call may be a lenient one.
func TestMoveRefusedAtALaterLevelIsTakenBack(t *testing.T) {
	for _, strict := range []bool{true, false} {
		t.Run(map[bool]string{true: "strict", false: "lenient"}[strict], func(t *testing.T) {
			onEachCutLedger(t, func(t *testing.T, ledger *cutLedger) {
				p, call := fourLevelPlugin(strict, ledger)
				rc := admit(t, p, call())
				// Another replica holds most of the user's budget, the third level.
				ledger.holdLedger.ReserveHold(holdRulesOrg, "user", redisKeyPart("user"), "daily", "", "other", 0.8, 0, 0, time.Minute, true)
				ledger.set(func(n int) (bool, bool) { return n > 3, n <= 3 })
				err := moveTo(p, rc, "dear")
				if err == nil {
					t.Fatal("0.8 + 0.6 fitted a $1 limit")
				}
				wantRetry(t, err)
				wantBoth(t, "while the ledger is silent", p, ledger, [4]float64{0.6, 0.6, 0.1, 0.1}, [4]float64{0.6, 0.6, 0.9, 0.1})

				ledger.set(nil)
				ledger.holdLedger.ReleaseHold(holdRulesOrg, "user", redisKeyPart("user"), "daily", "", "other")
				eventuallyBoth(t, "once it answers", p, ledger, 0.1, 4)
				rc.RunFinalizers()
				eventuallyBoth(t, "after the call", p, ledger, 0, 0)
			})
		})
	}
}

// A lenient call may go on to the dearer model while the ledger is silent. What
// it was to go back to before is then forgotten, not told to the ledger later.
func TestMoveMadeAfterOneThatIsStillOpen(t *testing.T) {
	onEachCutLedger(t, func(t *testing.T, ledger *cutLedger) {
		p, call := fourLevelPlugin(false, ledger)
		rc := admit(t, p, call())
		ledger.holdLedger.ReserveHold(holdRulesOrg, "user", redisKeyPart("user"), "daily", "", "other", 0.8, 0, 0, time.Minute, true)
		ledger.set(func(n int) (bool, bool) { return n > 3, n <= 3 })
		wantRetry(t, moveTo(p, rc, "dear"))
		if err := moveTo(p, rc, "dear"); err != nil {
			t.Fatalf("refused though nobody can say there is no room: %s", err.Message)
		}
		ledger.set(nil)
		time.Sleep(400 * time.Millisecond) // longer than the first wait of a retry
		wantBoth(t, "while it runs", p, ledger, [4]float64{0.6, 0.6, 0.6, 0.6}, [4]float64{0.6, 0.6, 0.9, 0.1})
		ledger.holdLedger.ReleaseHold(holdRulesOrg, "user", redisKeyPart("user"), "daily", "", "other")
		rc.RunFinalizers()
		eventuallyBoth(t, "after the call", p, ledger, 0, 0)
	})
}

// A call that ends while the ledger is silent holds nothing here at once, and
// nothing there as soon as the ledger answers: the release is never followed by
// a late return to the first amount.
func TestCallThatEndsWithAMoveOpenLeavesNoHold(t *testing.T) {
	onEachCutLedger(t, func(t *testing.T, ledger *cutLedger) {
		p, call := fourLevelPlugin(true, ledger)
		rc := admit(t, p, call())
		ledger.set(func(n int) (bool, bool) { return n >= 2, n <= 2 })
		wantUnavailable(t, moveTo(p, rc, "dear"))
		rc.RunFinalizers()
		wantBoth(t, "while the ledger is silent", p, ledger, [4]float64{}, [4]float64{0.6, 0.6, 0.1, 0.1})
		ledger.set(nil)
		eventuallyBoth(t, "once it answers", p, ledger, 0, 0)
		time.Sleep(400 * time.Millisecond) // longer than the first wait of a retry
		eventuallyBoth(t, "later", p, ledger, 0, 0)
	})
}

// A new call refused at a later level gives back what it held at the levels
// before it: here at once, and there as soon as the ledger answers the release.
func TestAdmissionRefusedAtALaterLevelIsGivenBack(t *testing.T) {
	onEachCutLedger(t, func(t *testing.T, ledger *cutLedger) {
		t.Run("the ledger is silent from the third level on", func(t *testing.T) {
			eachReply(t, func(t *testing.T, made bool) {
				p, call := fourLevelPlugin(true, ledger)
				ledger.set(func(n int) (bool, bool) { return n >= 3, n < 3 || (n == 3 && made) })
				wantUnavailable(t, refuse(t, p, call()))
				user := 0.0
				if made {
					user = 0.1
				}
				wantBoth(t, "while the ledger is silent", p, ledger, [4]float64{}, [4]float64{0.1, 0.1, user, 0})
				ledger.set(nil)
				eventuallyBoth(t, "once it answers", p, ledger, 0, 0)
			})
		})
		t.Run("the third level has no room and the releases get no answer", func(t *testing.T) {
			p, call := fourLevelPlugin(false, ledger)
			ledger.holdLedger.ReserveHold(holdRulesOrg, "user", redisKeyPart("user"), "daily", "", "other", 0.95, 0, 0, time.Minute, true)
			ledger.set(func(n int) (bool, bool) { return n > 3, n <= 3 })
			wantRetry(t, refuse(t, p, call()))
			wantBoth(t, "while the ledger is silent", p, ledger, [4]float64{}, [4]float64{0.1, 0.1, 0.95, 0})
			ledger.set(nil)
			ledger.holdLedger.ReleaseHold(holdRulesOrg, "user", redisKeyPart("user"), "daily", "", "other")
			eventuallyBoth(t, "once it answers", p, ledger, 0, 0)
		})
	})
}

// A refusal that this replica alone can give moves nothing and asks for no hold.
func TestMoveRefusedHereAsksTheLedgerForNoHold(t *testing.T) {
	onEachCutLedger(t, func(t *testing.T, ledger *cutLedger) {
		p, call := fourLevelPlugin(true, ledger)
		rc := admit(t, p, call())
		ledger.set(func(int) (bool, bool) { t.Error("the ledger was asked"); return false, true })
		if err := moveTo(p, rc, "tooDear"); err == nil {
			t.Fatal("$1.5 fitted the user's $1")
		}
		ledger.set(nil)
		first := [4]float64{0.1, 0.1, 0.1, 0.1}
		wantBoth(t, "after the refusal", p, ledger, first, first)
		rc.RunFinalizers()
	})
}

// A call can end while its move waits for the ledger: the release comes after
// the move, or the hold being placed would stay.
func TestCallThatEndsDuringAMoveLeavesNoHold(t *testing.T) {
	onEachCutLedger(t, func(t *testing.T, ledger *cutLedger) {
		p, call := fourLevelPlugin(true, ledger)
		rc := admit(t, p, call())
		asked, goOn := make(chan struct{}), make(chan struct{})
		ledger.set(func(n int) (bool, bool) {
			if n == 1 {
				close(asked)
				<-goOn
			}
			return false, true
		})
		moved, ended := make(chan struct{}), make(chan struct{})
		go func() { defer close(moved); _ = moveTo(p, rc, "dear") }()
		<-asked
		go func() { defer close(ended); rc.RunFinalizers() }()
		close(goOn)
		<-moved
		<-ended
		eventuallyBoth(t, "after both", p, ledger, 0, 0)
	})
}

// Under a hold that is not settled both models it may be booked under count, so
// neither has room for another call that would pass its limit with it.
func TestOpenMoveCountsForBothModels(t *testing.T) {
	onEachCutLedger(t, func(t *testing.T, ledger *cutLedger) {
		cfg, call := fourLevels()
		cfg.AdmissionEstimate, cfg.OrgLimit, cfg.HardLimit, cfg.Teams, cfg.Users = true, 0, false, nil, nil
		cfg.Keys[holdRulesKey] = &tenant.BudgetLevelConfig{PerModelAlone: true, PerModel: map[string]float64{"m": 1, "dear": 1}, Action: tenant.BudgetActionBlock}
		p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, cfg))
		p.SetAdmissionEstimator(priceList(map[string]float64{"m": 0.5, "dear": 0.6}))
		p.SetRedisBudget(ledger)
		rc := admit(t, p, call())
		ledger.set(func(int) (bool, bool) { return true, false })
		wantUnavailable(t, moveTo(p, rc, "dear"))
		wantHeld(t, p, 0.6, map[string]float64{"m": 0.5, "dear": 0.6})
		ledger.set(nil)
		for until := time.Now().Add(5 * time.Second); localHeld(p)["key"] != models.SpendMicros(0.5) && time.Now().Before(until); {
			time.Sleep(20 * time.Millisecond)
		}
		wantHeld(t, p, 0.5, map[string]float64{"m": 0.5, "dear": 0})
		rc.RunFinalizers()
		wantHeld(t, p, 0, map[string]float64{"m": 0, "dear": 0})
	})
}

// Fallbacks to a dearer model from many calls of one organization on three
// replicas never spend more than the smallest budget and leave no hold, on a
// ledger that answers and on one that loses every twentieth change. All that is
// left can still be spent then.
func TestFallbacksUnderContentionNeverOvershoot(t *testing.T) {
	for _, loses := range []bool{false, true} {
		t.Run(map[bool]string{false: "a healthy ledger", true: "a ledger that loses replies"}[loses], func(t *testing.T) {
			const dear, limit, calls = 0.125, 5.0, 64
			cfg, call := fourLevels()
			cfg.AdmissionEstimate = true
			cfg.OrgLimit, cfg.Teams["team"].Limit, cfg.Keys[holdRulesKey].Limit, cfg.Users["user"].Limit = 4*limit, 3*limit, 2*limit, limit
			prefix := crossReplicaPrefix(t, crossReplicaRedisClient(t))
			client := crossReplicaRedisClient(t)
			replicas, ledgers := make([]*Plugin, 3), make([]*cutLedger, 3)
			for i := range replicas {
				ledgers[i] = &cutLedger{holdLedger: redisstate.NewBudgetStore(client, prefix), held: func() (map[string]int64, int) { return redisHeld(t, client, prefix) }}
				if loses {
					ledgers[i].set(func(int) (bool, bool) {
						lost := rand.IntN(20) == 0
						return lost, !lost || rand.IntN(2) == 0 // half of the lost ones were made
					})
				}
				replicas[i] = New(nil, testPricing(), false, testTenantStore(holdRulesOrg, cfg))
				replicas[i].SetAdmissionEstimator(priceList(map[string]float64{"m": dear / 4, "dear": dear}))
				replicas[i].SetRedisBudget(ledgers[i])
			}
			var (
				wg              sync.WaitGroup
				served, refused atomic.Int64
			)
			start := time.Now()
			end := start.Add(2 * time.Second)
			for i := range calls {
				wg.Add(1)
				go func() {
					defer wg.Done()
					p := replicas[i%len(replicas)]
					for time.Now().Before(end) {
						rc := call()
						if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
							if res.Error.Code == "org_budget_exceeded" {
								return // all of it is spent
							}
							time.Sleep(time.Millisecond)
							continue
						}
						if err := moveTo(p, rc, "dear"); err != nil {
							rc.RunFinalizers()
							refused.Add(1)
							continue
						}
						settle(p, rc, "0.125")
						served.Add(1)
					}
				}()
			}
			wg.Wait()
			spent := float64(served.Load()) * dear
			t.Logf("%d calls served after a fallback and %d refused one in %v: $%v of $%v spent", served.Load(), refused.Load(), time.Since(start).Round(time.Millisecond), spent, limit)
			if spent > limit || spent == 0 {
				t.Errorf("$%v spent, want some of $%v and never more", spent, limit)
			}
			// They share one ledger, so all of them must reach it before any can see it empty.
			for _, ledger := range ledgers {
				ledger.set(nil)
			}
			for i, p := range replicas {
				eventuallyBoth(t, "after every call", p, ledgers[i], 0, 0)
			}
			for ; spent < limit; spent += dear {
				rc := admit(t, replicas[0], call())
				if err := moveTo(replicas[0], rc, "dear"); err != nil {
					t.Fatalf("refused with $%v spent and nothing held: %s", spent, err.Message)
				}
				settle(replicas[0], rc, "0.125")
			}
			refuse(t, replicas[0], call())
		})
	}
}

// What waits for the ledger is bounded, and starts again once it is empty.
func TestOwedHoldsAreBounded(t *testing.T) {
	ledger := newFakeSharedHoldBackend()
	cut := &cutLedger{holdLedger: ledger}
	cut.set(func(int) (bool, bool) { return true, false })
	var owes owedHolds
	owe := func() {
		r := &orgBudgetReservation{durable: cut, owes: &owes, expires: time.Now().Add(time.Minute),
			holds: []*orgHold{{counter: &orgBudgetCounter{}, id: "h", level: "org"}}}
		r.Release()
	}
	for range maxOwedHolds + 10 {
		owe()
	}
	waiting := func() int {
		owes.mu.Lock()
		defer owes.mu.Unlock()
		return len(owes.waiting)
	}
	if n := waiting(); n != maxOwedHolds {
		t.Fatalf("%d calls wait, want %d", n, maxOwedHolds)
	}
	cut.set(nil)
	for until := time.Now().Add(10 * time.Second); waiting() > 0; time.Sleep(20 * time.Millisecond) {
		if time.Now().After(until) {
			t.Fatalf("%d calls still wait", waiting())
		}
	}
}
