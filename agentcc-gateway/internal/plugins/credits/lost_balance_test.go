package credits

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const (
	configBalance = 10_000_000 // credit_balance of newKeyStore's prepaid key
	callHold      = 100_000    // the hold of lossyKey.call
)

// startGateway starts a gateway with newKeyStore's prepaid key. Gateways with
// the same prefix share one balance; each has a connection of its own to Redis.
// before, if any, sets what its start meets.
func startGateway(t *testing.T, prefix string, before func(*lossyKey)) *lossyKey {
	t.Helper()
	proxy, addr, db := newLossyRedis(t)
	proxy.client.SetCooldown(time.Millisecond)
	ks := newKeyStore()
	k := &lossyKey{t: t, proxy: proxy, plugin: New(true, ks), id: findKey(ks, "managed").ID, balance: configBalance,
		rdb: redis.NewClient(&redis.Options{Addr: addr, DB: db})}
	k.key = prefix + k.id
	t.Cleanup(func() { k.loseAll(); k.rdb.Close() })
	k.plugin.SetRedisCredit(redisstate.NewCreditStore(proxy.client, prefix))
	if before != nil {
		before(k)
	}
	k.plugin.SeedKeyBalances()
	return k
}

func newPrefix(t *testing.T) string {
	return fmt.Sprintf("test:lost-balance:%s:%d:", t.Name(), time.Now().UnixNano())
}

func anyCommand(string) bool { return true }

// isSeed picks the seed: a script with three keys and the balance.
func isSeed(cmd string) bool {
	return strings.HasPrefix(cmd, "*7\r\n") && strings.Contains(cmd, fmt.Sprintf("\r\n%d\r\n", configBalance))
}

func (k *lossyKey) goAway() { k.proxy.set(anyCommand, away, 1<<30) }

// comeBack lets Redis answer again. Each probe that failed meanwhile doubled the
// breaker's cooldown, so it is set back: the next command must reach Redis.
func (k *lossyKey) comeBack() {
	k.proxy.set(anyCommand, away, 0)
	k.proxy.client.SetCooldown(time.Millisecond)
	time.Sleep(2 * time.Millisecond) // the breaker's cooldown
}

func (k *lossyKey) loseAll() {
	k.rdb.Del(context.Background(), k.key, k.key+":holds", k.key+":holdexp", k.key+":settled")
}

func (k *lossyKey) loseBalance() { k.rdb.Del(context.Background(), k.key) }

func (k *lossyKey) putBalance(micros int64) {
	k.t.Helper()
	if err := k.rdb.Set(context.Background(), k.key, micros, 0).Err(); err != nil {
		k.t.Fatal(err)
	}
}

func (k *lossyKey) replay() { k.plugin.replayQueuedKeys(context.Background()) }

// wantStored checks the balance in Redis; -1 is none.
func (k *lossyKey) wantStored(want int64) {
	k.t.Helper()
	got, err := k.rdb.Get(context.Background(), k.key).Int64()
	if errors.Is(err, redis.Nil) {
		got = -1
	} else if err != nil {
		k.t.Fatal(err)
	}
	if got != want {
		k.t.Errorf("balance in Redis %d, want %d (-1 is none)", got, want)
	}
}

func (k *lossyKey) wantCall(id string, want int) *models.RequestContext {
	k.t.Helper()
	rc, status := k.call(id)
	if status != want {
		k.t.Errorf("%s: HTTP %d, want %d", id, status, want)
	}
	return rc
}

func (k *lossyKey) wantQueued(want int) {
	k.t.Helper()
	if got := k.queued(); got != want {
		k.t.Errorf("%d queued, want %d", got, want)
	}
}

func (k *lossyKey) wantLocal(want int64) {
	k.t.Helper()
	if got := k.plugin.keyStore.Get(k.id).BalanceMicros(); got != want {
		k.t.Errorf("local balance %d, want %d", got, want)
	}
}

// wantNoSeed checks that a call gets 503 and that the gateway sends no seed.
func (k *lossyKey) wantNoSeed() {
	k.t.Helper()
	k.proxy.set(isSeed, refuseWrite, 1_000)
	k.wantCall("after the loss", http.StatusServiceUnavailable)
	k.replay()
	if n := k.proxy.picked(); n != 0 {
		k.t.Errorf("%d seeds sent, want none", n)
	}
	k.proxy.set(isSeed, refuseWrite, 0)
	k.wantStored(-1)
}

// logged returns how many log lines so far contain text.
func logged(t *testing.T) func(text string) int {
	t.Helper()
	log, old := &lockedBuffer{}, slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(log, nil)))
	t.Cleanup(func() { slog.SetDefault(old) })
	return func(text string) int { return strings.Count(log.String(), text) }
}

const (
	lostLine    = "Redis has no balance for this key"
	seedLine    = "the key starts at its credit_balance"
	waitingLine = "they wait in memory"
)

// Redis fails during a call and comes back empty. The charge waits; it makes no
// balance that would refuse the key's calls for a lack of credits.
func TestChargeAfterALossMakesNoBalance(t *testing.T) {
	k := startGateway(t, newPrefix(t), nil)
	lines := logged(t)
	rc := k.wantCall("req-1", http.StatusOK)
	k.goAway()
	k.end(rc, 12_500)
	k.loseAll()
	k.comeBack()
	k.replay()
	k.wantStored(-1)
	k.wantCall("req-2", http.StatusServiceUnavailable)
	k.wantStored(-1)
	k.wantQueued(1)
	k.wantLocal(configBalance - 12_500)
	if n := lines(lostLine); n != 1 || lines("queued_charges=1 queued_micros=12500") != 1 {
		t.Errorf("%d lines about the loss, want one with the charge", n)
	}
	if sum := k.plugin.Drain(context.Background()); sum.PendingTTLSettlesRemaining != 1 {
		t.Errorf("drain = %+v, want one charge left", sum)
	}
}

// The charge itself is the first to meet the lost balance. It lowers the local
// balance once, whether its hold was in Redis or not.
func TestChargeThatMeetsTheLossCountsOnceLocally(t *testing.T) {
	for _, held := range []bool{true, false} {
		t.Run(fmt.Sprintf("hold in Redis %v", held), func(t *testing.T) {
			k := startGateway(t, newPrefix(t), nil)
			var rc *models.RequestContext
			if held {
				rc = k.wantCall("req-1", http.StatusOK)
			} else {
				rc = k.callHeldLocally("req-1")
			}
			k.loseAll()
			k.end(rc, 12_500)
			k.replay()
			k.wantCall("req-2", http.StatusServiceUnavailable)
			k.wantStored(-1)
			k.wantQueued(1)
			k.wantLocal(configBalance - 12_500)
		})
	}
}

// The hold of that charge is gone with the balance. Until Redis takes the charge,
// all of it counts against the next balance.
func TestChargeThatMeetsTheLossCountsInFull(t *testing.T) {
	prefix := newPrefix(t)
	k := startGateway(t, prefix, nil)
	lines := logged(t)
	rc := k.wantCall("req-1", http.StatusOK)
	k.loseAll()
	k.end(rc, 12_500)
	if n := lines("queued_charges=1 queued_micros=12500"); n != 1 {
		t.Errorf("%d lines about the loss, want one at once", n)
	}
	startGateway(t, prefix, nil)
	k.proxy.set(isCharge, refuseWrite, 1_000)
	k.wantCall("req-2", http.StatusOK)
	k.wantQueued(1)
	k.wantLocal(configBalance - 12_500 - callHold)
}

// Redis did not answer the seed at the start. The first call after it answers
// passes, and nobody has to restart the gateway.
func TestSeedWithoutAnAnswerIsSentAgain(t *testing.T) {
	for name, start := range map[string]func(*lossyKey){
		"Redis is away":                 (*lossyKey).goAway,
		"only the seed gets no answer":  func(k *lossyKey) { k.proxy.set(isSeed, away, 1_000) },
		"Redis refuses to write":        func(k *lossyKey) { k.proxy.set(isSeed, refuseWrite, 1_000) },
		"Redis is loading at the start": func(k *lossyKey) { k.proxy.set(anyCommand, loading, 1_000) },
	} {
		t.Run(name, func(t *testing.T) {
			lines := logged(t)
			k := startGateway(t, newPrefix(t), start)
			k.wantStored(-1)
			k.comeBack()
			rc := k.wantCall("req-1", http.StatusOK)
			k.wantStored(configBalance - callHold)
			k.end(rc, 12_500)
			k.want(12_500)
			if lines(seedLine) != 1 || lines("key_id="+k.id+" balance_usd=10") != 1 || lines(lostLine) != 0 {
				t.Error("want one line about the seed, with the key and the amount, and none about a loss")
			}
		})
	}
}

// Calls ran on the local balance while Redis was away from the start. Each is
// booked once on the balance that is seeded late, also the one that ends first
// after Redis answers.
func TestLateSeedComesBeforeTheWaitingCharges(t *testing.T) {
	k := startGateway(t, newPrefix(t), (*lossyKey).goAway)
	a, b, c := k.wantCall("a", http.StatusOK), k.wantCall("b", http.StatusOK), k.wantCall("c", http.StatusOK)
	k.end(a, 12_500)
	k.end(b, 30_000)
	k.comeBack()
	k.end(c, 10_000)
	k.wantStored(-1)
	k.wantQueued(3)
	k.end(k.wantCall("d", http.StatusOK), 0)
	k.wantQueued(0)
	k.replay()
	k.want(52_500)
	k.wantLocal(configBalance - 52_500)
}

// Two gateways started without Redis, and one has charges. Every order ends at
// the same balance.
func TestLateSeedOfTwoGateways(t *testing.T) {
	for name, order := range map[string]func(quiet, busy *lossyKey, running *models.RequestContext){
		"the quiet one first": func(quiet, busy *lossyKey, running *models.RequestContext) {
			quiet.replay()
			busy.end(running, 30_000)
			busy.replay()
		},
		"the busy one first": func(quiet, busy *lossyKey, running *models.RequestContext) {
			busy.replay()
			quiet.replay()
			busy.end(running, 30_000)
		},
		"a charge before both seeds": func(quiet, busy *lossyKey, running *models.RequestContext) {
			busy.end(running, 30_000)
			busy.wantStored(-1)
			quiet.replay()
			busy.replay()
		},
	} {
		t.Run(name, func(t *testing.T) {
			prefix := newPrefix(t)
			quiet, busy := startGateway(t, prefix, (*lossyKey).goAway), startGateway(t, prefix, (*lossyKey).goAway)
			busy.end(busy.wantCall("a", http.StatusOK), 12_500)
			running := busy.wantCall("b", http.StatusOK)
			quiet.comeBack()
			busy.comeBack()
			order(quiet, busy, running)
			busy.want(42_500)
			quiet.end(quiet.wantCall("c", http.StatusOK), 0)
			busy.end(busy.wantCall("d", http.StatusOK), 0)
			busy.want(42_500)
		})
	}
}

// Redis loses the balance under two running gateways. Neither seeds: the other
// may have charged the key. When a third one brings a balance, at its start or
// late, the charges that wait in both are booked once.
func TestRunningGatewaysDoNotSeedAfterALoss(t *testing.T) {
	for name, start := range map[string]func(*lossyKey){"seed at the start": nil, "late seed": (*lossyKey).goAway} {
		t.Run(name, func(t *testing.T) {
			prefix := newPrefix(t)
			a, b := startGateway(t, prefix, nil), startGateway(t, prefix, nil)
			held, local := a.wantCall("a", http.StatusOK), b.callHeldLocally("b")
			for _, k := range []*lossyKey{a, b} {
				k.goAway()
			}
			a.end(held, 12_500)
			b.end(local, 30_000)
			a.loseAll()
			for _, k := range []*lossyKey{a, b} {
				k.comeBack()
				k.wantNoSeed()
				k.wantQueued(1)
			}
			c := startGateway(t, prefix, start)
			c.comeBack()
			c.end(c.wantCall("c", http.StatusOK), 0)
			for _, k := range []*lossyKey{a, b, a, b} {
				k.replay()
				k.wantQueued(0)
			}
			a.want(42_500)
			a.end(a.wantCall("d", http.StatusOK), 0)
			b.end(b.wantCall("e", http.StatusOK), 0)
			a.want(42_500)
		})
	}
}

// The first answer ends the debt, also when it is that a balance is there, and
// also for a key without calls. A balance that Redis loses later is not seeded.
func TestFirstAnswerEndsTheDebt(t *testing.T) {
	const old = 4_000_000
	for name, answer := range map[string]func(*lossyKey){
		"the replay's seed": func(k *lossyKey) {
			k.comeBack()
			k.replay()
		},
		"a call's lookup while the seed is refused": func(k *lossyKey) {
			k.comeBack()
			k.proxy.set(isSeed, refuseWrite, 1_000)
			k.end(k.wantCall("req-1", http.StatusOK), 0)
		},
	} {
		t.Run(name, func(t *testing.T) {
			k := startGateway(t, newPrefix(t), (*lossyKey).goAway)
			k.putBalance(old)
			answer(k)
			k.wantStored(old)
			k.loseBalance()
			k.wantNoSeed()
		})
	}
}

// Redis made the balance but its answer was lost. The seed that is sent again
// changes nothing, and ends the debt.
func TestSeedWithALostAnswerCountsOnce(t *testing.T) {
	k := startGateway(t, newPrefix(t), func(k *lossyKey) { k.proxy.set(isSeed, loseAnswer, 1) })
	k.wantPicked(1)
	k.wantStored(configBalance)
	k.putBalance(9_000_000) // another gateway charged the key
	k.replay()
	k.wantStored(9_000_000)
	k.loseBalance()
	k.wantNoSeed()
}

// Redis comes back with the balance that it had before the gateway started.
func TestLateSeedLeavesAnOldBalance(t *testing.T) {
	lines := logged(t)
	k := startGateway(t, newPrefix(t), (*lossyKey).goAway)
	k.putBalance(4_000_000)
	k.end(k.wantCall("req-1", http.StatusOK), 12_500)
	k.comeBack()
	k.wantCall("req-2", http.StatusOK)
	k.wantStored(4_000_000 - 12_500 - callHold)
	if n := lines(seedLine); n != 0 {
		t.Errorf("%d lines about a seed, want none", n)
	}
}

// The log names a lost balance once for each loss, not for each call, and not
// while the gateway is still to seed it.
func TestLostBalanceIsLoggedOnce(t *testing.T) {
	lines := logged(t)
	k := startGateway(t, newPrefix(t), nil)
	for want := 1; want <= 2; want++ {
		k.loseAll()
		for i := range 5 {
			k.wantCall(fmt.Sprint("lost-", want, "-", i), http.StatusServiceUnavailable)
		}
		if n := lines(lostLine); n != want {
			t.Errorf("%d lines after loss %d", n, want)
		}
		k.putBalance(1_000_000)
		k.end(k.wantCall(fmt.Sprint("back-", want), http.StatusOK), 0)
	}

	owes := startGateway(t, newPrefix(t), func(k *lossyKey) { k.proxy.set(isSeed, refuseWrite, 1_000) })
	owes.wantCall("owed", http.StatusServiceUnavailable)
	if n := lines(lostLine); n != 2 {
		t.Errorf("%d lines, want no new one while the seed is owed", n)
	}
}

// The replay books the charge that waited, and no call sees the balance that is
// back. The next loss is a new one.
func TestNextLossIsLoggedWithoutACallBetween(t *testing.T) {
	lines := logged(t)
	k := startGateway(t, newPrefix(t), nil)
	first, second := k.wantCall("req-1", http.StatusOK), k.wantCall("req-2", http.StatusOK)
	k.loseAll()
	k.end(first, 12_500)
	k.putBalance(1_000_000)
	k.replay()
	k.wantQueued(0)
	k.loseAll()
	k.end(second, 12_500)
	if n := lines(lostLine); n != 2 {
		t.Errorf("%d lines after two losses", n)
	}
}

// A call without a cost ends after Redis lost the balance. Its hold makes no
// balance, does not wait, and is back in the local balance.
func TestReleaseAfterALossMakesNoBalance(t *testing.T) {
	for _, waited := range []bool{false, true} {
		t.Run(fmt.Sprintf("the release waited %v", waited), func(t *testing.T) {
			k := startGateway(t, newPrefix(t), nil)
			rc := k.wantCall("req-1", http.StatusOK)
			if waited {
				k.goAway()
				k.end(rc, 0)
				k.wantQueued(1)
				k.loseBalance()
				k.comeBack()
				k.replay()
			} else {
				k.loseBalance()
				k.end(rc, 0)
			}
			k.wantStored(-1)
			k.wantQueued(0)
			k.wantLocal(configBalance)
		})
	}
}

// The shutdown seeds first too.
func TestDrainSeedsBeforeItCharges(t *testing.T) {
	k := startGateway(t, newPrefix(t), (*lossyKey).goAway)
	k.end(k.wantCall("req-1", http.StatusOK), 12_500)
	k.comeBack()
	if sum := k.plugin.Drain(context.Background()); sum.PendingTTLSettlesFlushed != 1 || sum.PendingTTLSettlesRemaining != 0 {
		t.Errorf("drain = %+v, want one charge sent", sum)
	}
	k.want(12_500)
}

// Another caller takes the open breaker's probe and goes away. The breaker then
// asks Redis itself and closes. That is no answer to the seed, which is still
// owed.
func TestClosedBreakerIsNoAnswerToTheSeed(t *testing.T) {
	k := startGateway(t, newPrefix(t), (*lossyKey).goAway)
	// The seed at the start and these two make the three failures that open it.
	// Until Redis is back, a later look can find its short cooldown over.
	k.proxy.client.SetCooldown(time.Hour)
	k.replay()
	k.replay()
	if k.proxy.client.Available() {
		t.Fatal("the breaker is not open after three failures")
	}
	k.proxy.client.SetCooldown(time.Millisecond)
	k.comeBack()
	gone, cancel := context.WithCancel(context.Background())
	cancel()
	if err := k.proxy.client.Do(func(rdb redis.UniversalClient) error { return rdb.Ping(gone).Err() }); !errors.Is(err, context.Canceled) {
		t.Fatalf("the probe ended with %v, want its caller's end", err)
	}
	k.proxy.client.SetCooldown(time.Hour) // from here only an answer closes it
	for deadline := time.Now().Add(10 * time.Second); !k.proxy.client.Available(); time.Sleep(time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the breaker stays open")
		}
	}
	k.wantStored(-1)
	k.replay() // no call on the key
	k.wantStored(configBalance)
}

// A check waits for the flush. A store that does not take the seed is not asked
// for the charges behind it.
func TestFlushStopsAtTheOwedSeed(t *testing.T) {
	k := startGateway(t, newPrefix(t), (*lossyKey).goAway)
	k.end(k.wantCall("req-1", http.StatusOK), 12_500)
	k.comeBack()
	k.proxy.set(func(cmd string) bool { return isSeed(cmd) || isCharge(cmd) }, refuseWrite, 1_000)
	k.replay()
	k.wantPicked(1)
	k.proxy.set(anyCommand, refuseWrite, 0)
	k.replay()
	k.want(12_500)
}

// Redis answers that it loads its data. That says nothing about the balance, so
// the seed is still owed.
func TestLoadingRedisIsNoAnswerToTheSeed(t *testing.T) {
	for _, stored := range []int64{4_000_000, -1} {
		t.Run(fmt.Sprintf("balance after loading %d", stored), func(t *testing.T) {
			k := startGateway(t, newPrefix(t), (*lossyKey).goAway)
			if stored >= 0 {
				k.putBalance(stored)
			}
			k.comeBack()
			k.proxy.set(anyCommand, loading, 1_000)
			k.replay()
			k.wantStored(stored)
			k.proxy.set(anyCommand, loading, 0)
			k.wantCall("req-1", http.StatusOK)
			if stored < 0 {
				stored = configBalance
			}
			k.wantStored(stored - callHold)
		})
	}
}

// Redis comes back empty while the breaker is in a long cooldown, as after many
// failed probes. The replays drop the releases, keep the charges, and warn once;
// the charges are booked when a balance is there.
func TestChargesWaitForABalanceAfterALongCooldown(t *testing.T) {
	const n = keyFlushBatch + 4
	lines := logged(t)
	prefix := newPrefix(t)
	k := startGateway(t, prefix, nil)
	var running []*models.RequestContext
	for i := range 2 * n {
		running = append(running, k.wantCall(fmt.Sprint("req-", i), http.StatusOK))
	}
	k.proxy.client.SetCooldown(time.Hour)
	k.goAway()
	for i, rc := range running {
		k.end(rc, int64(i%2)*12_500)
	}
	k.wantQueued(2 * n)
	if k.proxy.client.Available() {
		t.Fatal("the breaker is not open after the failures")
	}
	k.loseAll()
	k.comeBack()
	for range 3 {
		k.replay()
		k.wantQueued(n)
	}
	k.wantStored(-1)
	if lost, waiting := lines(lostLine), lines(waitingLine); lost != 1 || waiting != 0 {
		t.Errorf("%d lines about the loss and %d about the queue, want 1 and 0", lost, waiting)
	}

	startGateway(t, prefix, nil)
	k.replay()
	k.wantQueued(0)
	k.want(n * 12_500)
}

// Charges and releases wait together. The replay ends, drops the releases, keeps
// the charges for as long as no balance is there, and warns once.
func TestChargesWaitForABalance(t *testing.T) {
	const n = keyFlushBatch + 4
	lines := logged(t)
	prefix := newPrefix(t)
	k := startGateway(t, prefix, nil)
	var running []*models.RequestContext
	for i := range 2 * n {
		running = append(running, k.wantCall(fmt.Sprint("req-", i), http.StatusOK))
	}
	k.goAway()
	for i, rc := range running {
		k.end(rc, int64(i%2)*12_500)
	}
	k.wantQueued(2 * n)
	k.loseAll()
	k.comeBack()
	for range 3 {
		k.replay()
		k.wantQueued(n)
	}
	k.wantStored(-1)
	if lost, waiting := lines(lostLine), lines(waitingLine); lost != 1 || waiting != 0 {
		t.Errorf("%d lines about the loss and %d about the queue, want 1 and 0", lost, waiting)
	}

	startGateway(t, prefix, nil)
	// The holds are gone, so what the check does not send yet counts in full.
	rc := k.wantCall("next", http.StatusOK)
	k.wantQueued(n - keyFlushBatch)
	k.wantLocal(configBalance - n*12_500 - callHold)
	k.end(rc, 0)
	k.replay()
	k.replay()
	k.wantQueued(0)
	k.want(n * 12_500)
}

// The scripts that a gateway before this version runs, without the part that
// gives expired holds back.
var (
	oldRelease = redis.NewScript(`
local held = tonumber(redis.call('HGET', KEYS[2], ARGV[1]))
if not held then
    return tonumber(redis.call('GET', KEYS[1]) or '0')
end
redis.call('HDEL', KEYS[2], ARGV[1])
redis.call('ZREM', KEYS[3], ARGV[1])
return redis.call('INCRBY', KEYS[1], held)
`)
	oldSettle = redis.NewScript(`
local actual = tonumber(ARGV[2])
if redis.call('HEXISTS', KEYS[4], ARGV[1]) == 1 then
    return tonumber(redis.call('GET', KEYS[1]) or '0')
end
local held = tonumber(redis.call('HGET', KEYS[2], ARGV[1]) or '0')
redis.call('HDEL', KEYS[2], ARGV[1])
redis.call('ZREM', KEYS[3], ARGV[1])
redis.call('HSET', KEYS[4], ARGV[1], actual)
redis.call('EXPIRE', KEYS[4], 3600)
return redis.call('DECRBY', KEYS[1], actual - held)
`)
)

func (k *lossyKey) runOld(script *redis.Script, args ...any) {
	k.t.Helper()
	keys := []string{k.key, k.key + ":holds", k.key + ":holdexp", k.key + ":settled"}
	if err := script.Run(context.Background(), k.rdb, keys, args...).Err(); err != nil {
		k.t.Fatal(err)
	}
}

// During a rollout old gateways share the balance. Both book a hold id once.
func TestOldGatewayOnTheSameBalance(t *testing.T) {
	k := startGateway(t, newPrefix(t), nil)
	a, b := k.wantCall("a", http.StatusOK), k.wantCall("b", http.StatusOK)
	k.runOld(oldSettle, a.Billing.KeyHoldID, 12_500)
	k.runOld(oldRelease, b.Billing.KeyHoldID)
	k.end(a, 12_500)
	k.end(b, 0)
	k.want(12_500)

	// An old gateway still makes a balance out of its charge. The late seed
	// cannot tell it from a real one, and leaves it.
	k = startGateway(t, newPrefix(t), (*lossyKey).goAway)
	k.runOld(oldSettle, "old-call", 12_500)
	k.comeBack()
	k.wantCall("c", http.StatusPaymentRequired)
	k.wantStored(-12_500)
}
