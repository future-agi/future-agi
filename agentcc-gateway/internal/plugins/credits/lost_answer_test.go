package credits

import (
	"bytes"
	"context"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// fault is what a lossyRedis does with a command it was told to pick.
type fault int

const (
	loseAnswer       fault = iota // Redis runs the command, the client never hears of it
	breakConnection               // Redis runs the command, then the connection ends: go-redis sends it again
	refuseWrite                   // Redis does not run the command and answers that it is full
	breakThenLoading              // breakConnection, and then Redis answers that it is loading
	loading                       // Redis does not run the command and answers that it is loading
	away                          // Redis does not run the command, and the connection ends
)

// lossyRedis is a TCP proxy in front of a real Redis.
type lossyRedis struct {
	mu    sync.Mutex
	pick  func(cmd string) bool
	fault fault
	left  int // how many more commands to pick
	hits  int

	client *redisstate.Client // the gateway's
}

func (l *lossyRedis) set(pick func(string) bool, f fault, times int) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.pick, l.fault, l.left, l.hits = pick, f, times, 0
}

func (l *lossyRedis) picked() int {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.hits
}

func (l *lossyRedis) picks(cmd string) (fault, bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	f := l.fault
	if f == breakThenLoading && l.hits == 0 {
		f = breakConnection
	}
	return f, l.left > 0 && l.pick(cmd)
}

func (l *lossyRedis) hit() {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.left--
	l.hits++
}

func (l *lossyRedis) serve(client net.Conn, addr string) {
	defer client.Close()
	server, err := net.Dial("tcp", addr)
	if err != nil {
		return
	}
	defer server.Close()
	picked := make(chan fault, 1)
	go func() {
		defer server.Close()
		buf := make([]byte, 1<<16)
		for {
			n, err := client.Read(buf)
			if err != nil {
				return
			}
			if f, ok := l.picks(string(buf[:n])); ok {
				if f == away {
					l.hit()
					return
				}
				if f == refuseWrite || f == breakThenLoading || f == loading {
					l.hit()
					reply := "-OOM command not allowed when used memory > 'maxmemory'.\r\n"
					if f != refuseWrite {
						reply = "-LOADING Redis is loading the dataset in memory\r\n"
					}
					client.Write([]byte(reply))
					continue
				}
				picked <- f
			}
			if _, err := server.Write(buf[:n]); err != nil {
				return
			}
		}
	}()
	buf := make([]byte, 1<<16)
	for {
		n, err := server.Read(buf)
		if err != nil {
			return
		}
		select {
		case f := <-picked:
			// Not run yet: go-redis sends the whole script next.
			if !strings.HasPrefix(string(buf[:n]), "-NOSCRIPT") {
				l.hit()
				if f == breakConnection {
					return
				}
				continue
			}
		default:
		}
		if _, err := client.Write(buf[:n]); err != nil {
			return
		}
	}
}

// newLossyRedis is a lossyRedis in front of the test Redis, whose address and
// database it also returns.
func newLossyRedis(t *testing.T) (proxy *lossyRedis, addr string, db int) {
	t.Helper()
	addr = os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	db = 3
	if v := os.Getenv("TEST_REDIS_DB"); v != "" {
		db, _ = strconv.Atoi(v)
	}
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	proxy = &lossyRedis{}
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go proxy.serve(conn, addr)
		}
	}()
	proxy.client, _, err = redisstate.NewResilientClient(redisstate.Config{Address: ln.Addr().String(), DB: db, Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { proxy.client.Close(); ln.Close() })
	return proxy, addr, db
}

// A charge names the settled hash or is a plain DECRBY; a hold script has four
// arguments after its three keys.
func isCharge(cmd string) bool {
	return strings.HasPrefix(cmd, "*3\r\n$6\r\ndecrby\r\n") || strings.Contains(cmd, ":settled\r\n")
}
func isHold(cmd string) bool {
	return strings.HasPrefix(cmd, "*10\r\n") && strings.Contains(cmd, ":holdexp\r\n") && !strings.Contains(cmd, ":settled\r\n")
}
func isWrite(cmd string) bool { return isCharge(cmd) || isHold(cmd) }

// lossyKey is a prepaid key whose balance is in a Redis behind a lossyRedis.
type lossyKey struct {
	t       *testing.T
	proxy   *lossyRedis
	plugin  *Plugin
	id      string
	balance int64
	rdb     *redis.Client // not through the proxy
	key     string
}

func newLossyKey(t *testing.T, balance int64) *lossyKey {
	t.Helper()
	proxy, addr, db := newLossyRedis(t)
	prefix := fmt.Sprintf("test:lost-answer:%s:%d:", t.Name(), time.Now().UnixNano())
	ks := newKeyStore()
	k := &lossyKey{t: t, proxy: proxy, plugin: New(true, ks), id: findKey(ks, "managed").ID, balance: balance,
		rdb: redis.NewClient(&redis.Options{Addr: addr, DB: db})}
	k.key = prefix + k.id
	t.Cleanup(func() {
		k.rdb.Del(context.Background(), k.key, k.key+":holds", k.key+":holdexp", k.key+":settled")
		k.rdb.Close()
	})
	store := redisstate.NewCreditStore(proxy.client, prefix)
	if !store.SetBalance(k.id, balance) {
		t.Fatal("no balance set")
	}
	k.plugin.SetRedisCredit(store)
	return k
}

// call runs a call's check, with a hold of 100,000 micros, and returns its status.
func (k *lossyKey) call(id string) (*models.RequestContext, int) {
	k.t.Helper()
	rc := makeRC(k.id, "managed")
	rc.RequestID = id
	rc.Metadata["billing_estimate"] = "0.1"
	if res := k.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
		return rc, res.Error.Status
	}
	return rc, http.StatusOK
}

// callHeldLocally is call while Redis does not take the hold.
func (k *lossyKey) callHeldLocally(id string) *models.RequestContext {
	k.t.Helper()
	k.proxy.set(isHold, refuseWrite, 1)
	rc, status := k.call(id)
	if status != http.StatusOK || k.proxy.picked() != 1 || rc.Billing.KeyHoldInRedis {
		k.t.Fatalf("status %d, %d holds refused, in Redis %v", status, k.proxy.picked(), rc.Billing.KeyHoldInRedis)
	}
	return rc
}

// end finishes a call that cost micros.
func (k *lossyKey) end(rc *models.RequestContext, micros int64) {
	k.t.Helper()
	if micros > 0 {
		rc.Metadata["cost"] = fmt.Sprintf("%.6f", auth.MicrosToUSD(micros))
	}
	k.plugin.ProcessResponse(context.Background(), rc)
}

// want checks what Redis has: the balance after spent micros, and no hold.
func (k *lossyKey) want(spent int64) {
	k.t.Helper()
	ctx := context.Background()
	balance, err := k.rdb.Get(ctx, k.key).Int64()
	if err != nil {
		k.t.Fatal(err)
	}
	holds, err := k.rdb.HGetAll(ctx, k.key+":holds").Result()
	if err != nil {
		k.t.Fatal(err)
	}
	if got := k.balance - balance; got != spent || len(holds) != 0 {
		k.t.Errorf("the balance fell by %d, want %d; holds left: %v", got, spent, holds)
	}
}

func (k *lossyKey) wantPicked(n int) {
	k.t.Helper()
	if got := k.proxy.picked(); got != n {
		k.t.Fatalf("%d commands met the fault, want %d", got, n)
	}
}

// A charge whose answer is lost, or that go-redis sends again, counts once.
func TestChargeWithoutAHoldInRedisCountsOnce(t *testing.T) {
	for _, tc := range []struct {
		name  string
		fault fault
		times int
	}{
		{"the answer is lost", loseAnswer, 1},
		{"the flush's answer is lost too", loseAnswer, 2},
		{"the connection breaks", breakConnection, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			k := newLossyKey(t, 1_000_000)
			rc := k.callHeldLocally("req-1")
			k.proxy.set(isCharge, tc.fault, tc.times)
			k.end(rc, 30_000)
			k.plugin.flushUnrecorded(k.id)
			k.plugin.flushUnrecorded(k.id)
			k.wantPicked(tc.times)
			k.want(30_000)
		})
	}
}

// A hold that go-redis sends again is taken once, also when the first one left
// less than a second hold.
func TestHoldSentTwiceIsTakenOnce(t *testing.T) {
	for _, balance := range []int64{1_000_000, 150_000} {
		t.Run(fmt.Sprint(balance), func(t *testing.T) {
			k := newLossyKey(t, balance)
			k.proxy.set(isHold, breakConnection, 1)
			rc, status := k.call("req-1")
			k.wantPicked(1)
			if status != http.StatusOK {
				t.Errorf("HTTP %d, want the call to pass", status)
			}
			k.end(rc, 30_000)
			k.want(30_000)
		})
	}
}

// A hold that Redis took without an answer ends with its call, not with its
// lifetime.
func TestHoldWithALostAnswerEndsWithItsCall(t *testing.T) {
	for _, cost := range []int64{30_000, 0} {
		t.Run(fmt.Sprint(cost), func(t *testing.T) {
			k := newLossyKey(t, 1_000_000)
			k.proxy.set(isHold, loseAnswer, 1)
			rc, status := k.call("req-1")
			k.wantPicked(1)
			if status != http.StatusOK {
				t.Fatalf("HTTP %d", status)
			}
			k.end(rc, cost)
			k.want(cost)
		})
	}
}

// A charge that Redis did not take yet counts at the key's next check.
func TestQueuedChargeCountsAtTheNextCheck(t *testing.T) {
	for _, held := range []bool{true, false} {
		t.Run(fmt.Sprintf("hold in Redis %v", held), func(t *testing.T) {
			k := newLossyKey(t, 250_000)
			var rc *models.RequestContext
			if held {
				rc, _ = k.call("req-1")
			} else {
				rc = k.callHeldLocally("req-1")
			}
			k.proxy.set(isWrite, refuseWrite, 1_000)
			k.end(rc, 200_000)
			if _, status := k.call("req-2"); status != http.StatusPaymentRequired {
				t.Errorf("HTTP %d with 50,000 left for a hold of 100,000, want 402", status)
			}
			if got := k.plugin.keyStore.Get(k.id).BalanceMicros(); got != 50_000 {
				t.Errorf("local balance %d, want 50,000", got)
			}
			k.proxy.set(isWrite, refuseWrite, 0)
			k.plugin.flushUnrecorded(k.id)
			k.want(200_000)
		})
	}
}

func (k *lossyKey) queued() int {
	state := k.plugin.keyHoldStateFor(k.id)
	state.mu.Lock()
	defer state.mu.Unlock()
	return state.queued()
}

// Redis forgets a booked hold id an hour after the key's last charge. The
// charge of a key that gets no more calls is sent again before that.
func TestQueuedChargeIsSentAgainWithoutACall(t *testing.T) {
	k := newLossyKey(t, 1_000_000)
	k.plugin.keyReplayEvery = 5 * time.Millisecond
	rc, _ := k.call("req-1")
	k.proxy.set(isCharge, loseAnswer, 1)
	k.end(rc, 30_000)
	k.wantPicked(1)
	if n := k.queued(); n != 1 {
		t.Fatalf("%d queued, want the charge", n)
	}
	k.plugin.StartSettlementReplay(context.Background())
	defer k.plugin.StopSettlementReplay()
	for deadline := time.Now().Add(10 * time.Second); k.queued() > 0; time.Sleep(time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the charge is still queued")
		}
	}
	k.rdb.Del(context.Background(), k.key+":settled")
	k.plugin.flushUnrecorded(k.id)
	k.want(30_000)
}

// Drain reports what it sends, so the replay has ended before it starts.
func TestDrainEndsTheReplay(t *testing.T) {
	p := New(true, newKeyStore())
	p.keyReplayEvery = time.Millisecond
	store := &drainTestTTLRedis{available: true, balance: 1_000_000, holds: map[string]int64{}}
	p.SetRedisCredit(store)
	p.StartSettlementReplay(context.Background())
	queue := func() *keyHoldState {
		state := p.keyHoldStateFor("key-1")
		state.mu.Lock()
		defer state.mu.Unlock()
		state.pendingTTLSettles = append(state.pendingTTLSettles, pendingKeySettle{holdID: "hold-1", actualMicros: 30_000})
		return state
	}
	left := func(state *keyHoldState) int {
		state.mu.Lock()
		defer state.mu.Unlock()
		return len(state.pendingTTLSettles)
	}
	state := queue()
	for deadline := time.Now().Add(10 * time.Second); left(state) > 0; time.Sleep(time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the replay does not run")
		}
	}
	p.Drain(context.Background())
	queue()
	time.Sleep(50 * time.Millisecond)
	if left(state) != 1 {
		t.Fatal("the replay still runs after Drain")
	}
	if sum := p.Drain(context.Background()); sum.PendingTTLSettlesFlushed != 1 {
		t.Fatalf("drain = %+v, want one charge sent", sum)
	}
}

// Redis is asked once while it refuses, not once for each queued charge: the
// check of a call waits for the flush.
func TestFlushStopsAtTheFirstRefusal(t *testing.T) {
	k := newLossyKey(t, 1_000_000)
	k.proxy.set(isWrite, refuseWrite, 1_000)
	for i := range 5 {
		rc, _ := k.call(fmt.Sprint("req-", i))
		k.end(rc, 10_000)
	}
	k.proxy.set(isWrite, refuseWrite, 1_000)
	k.plugin.flushUnrecorded(k.id)
	k.wantPicked(1)
	k.proxy.set(isWrite, refuseWrite, 0)
	k.plugin.flushUnrecorded(k.id)
	k.want(50_000)
}

// At shutdown one lost answer does not leave the other charges behind.
func TestDrainGoesOnAfterALostAnswer(t *testing.T) {
	k := newLossyKey(t, 1_000_000)
	k.proxy.set(isWrite, refuseWrite, 1_000)
	for i := range 20 {
		rc, _ := k.call(fmt.Sprint("req-", i))
		k.end(rc, 10_000)
	}
	k.proxy.set(isCharge, loseAnswer, 1)
	sum := k.plugin.Drain(context.Background())
	k.wantPicked(1)
	if sum.PendingTTLSettlesFlushed != 20 || sum.PendingTTLSettlesRemaining != 0 {
		t.Errorf("drain = %+v, want 20 charges sent", sum)
	}
	k.want(200_000)
}

// queueCharges ends n calls of 10,000 micros while Redis refuses to write.
func (k *lossyKey) queueCharges(n int) {
	k.t.Helper()
	k.proxy.set(isWrite, refuseWrite, 1_000)
	for i := range n {
		rc, _ := k.call(fmt.Sprint("queued-", i))
		k.end(rc, 10_000)
	}
	k.proxy.set(isWrite, refuseWrite, 0)
	if got := k.queued(); got != n {
		k.t.Fatalf("%d charges queued, want %d", got, n)
	}
}

// A check sends a few of the waiting charges, so a long queue does not hold up
// the call. The others still count, in the check and in the local balance that
// serves when Redis is gone again.
func TestCheckSendsAFewChargesAndCountsTheRest(t *testing.T) {
	k := newLossyKey(t, 550_000)
	k.queueCharges(40)
	rc, status := k.call("req-1")
	if status != http.StatusOK || k.queued() != 40-keyFlushBatch {
		t.Fatalf("HTTP %d, %d still queued, want 200 and %d", status, k.queued(), 40-keyFlushBatch)
	}
	local := k.plugin.keyStore.Get(k.id).BalanceMicros
	if got := local(); got != 50_000 {
		t.Errorf("local balance %d, want 50,000", got)
	}
	if _, status := k.call("req-2"); status != http.StatusPaymentRequired {
		t.Errorf("HTTP %d with 50,000 left for a hold of 100,000, want 402", status)
	}
	k.end(rc, 10_000)
	if got := local(); got != 140_000 {
		t.Errorf("local balance %d after the charge, want 140,000", got)
	}
	k.plugin.replayQueuedKeys(context.Background())
	k.want(410_000)
}

// Redis gives a hold back when its time ends. The whole charge counts from then.
func TestWaitingChargeCountsInFullWhenItsHoldExpired(t *testing.T) {
	k := newLossyKey(t, 290_000)
	k.plugin.keyHoldTTL = 20 * time.Millisecond
	rc, _ := k.call("req-1")
	k.proxy.set(isCharge, refuseWrite, 1_000)
	k.end(rc, 200_000)
	time.Sleep(30 * time.Millisecond)
	if _, status := k.call("req-2"); status != http.StatusPaymentRequired {
		t.Errorf("HTTP %d with 90,000 left for a hold of 100,000, want 402", status)
	}
	k.proxy.set(isCharge, refuseWrite, 0)
	k.plugin.flushUnrecorded(k.id)
	k.want(200_000)
}

type cancelOnSettle struct {
	*drainTestTTLRedis
	cancel context.CancelFunc
}

func (c cancelOnSettle) SettleKeyHold(keyID, holdID string, micros int64) (int64, bool, bool) {
	c.cancel()
	return c.drainTestTTLRedis.SettleKeyHold(keyID, holdID, micros)
}

// The time for the shutdown also ends the drain inside one key's long queue.
func TestDrainEndsWithItsContextInsideAQueue(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	p := New(true, newKeyStore())
	p.SetRedisCredit(cancelOnSettle{&drainTestTTLRedis{available: true, balance: 1_000_000, holds: map[string]int64{}}, cancel})
	state := p.keyHoldStateFor("key-1")
	for i := range 40 {
		state.pendingTTLSettles = append(state.pendingTTLSettles, pendingKeySettle{holdID: fmt.Sprint("hold-", i), actualMicros: 1})
	}
	if sum := p.Drain(ctx); !sum.TimedOut || sum.PendingTTLSettlesFlushed != keyFlushBatch || sum.PendingTTLSettlesRemaining != 40-keyFlushBatch {
		t.Fatalf("drain = %+v, want one batch sent and a time-out", sum)
	}
}

// Charges that Redis does not take for minutes show in the log, with their
// number and not once for each key.
func TestReplayLogsWhatStillWaits(t *testing.T) {
	p := New(true, newKeyStore())
	store := &drainTestTTLRedis{available: false, balance: 1_000_000, holds: map[string]int64{}}
	p.SetRedisCredit(store)
	for _, id := range []string{"key-1", "key-2"} {
		p.keyHoldStateFor(id).pendingTTLSettles = []pendingKeySettle{{holdID: id, actualMicros: 1}}
	}
	log := &lockedBuffer{}
	defer slog.SetDefault(slog.Default())
	slog.SetDefault(slog.New(slog.NewTextHandler(log, nil)))
	p.replayQueuedKeys(context.Background())
	if got := log.String(); strings.Count(got, "\n") != 1 || !strings.Contains(got, "waiting=2") {
		t.Errorf("log %q, want one line with two waiting", got)
	}
	store.available = true
	p.replayQueuedKeys(context.Background())
	if got := log.String(); strings.Count(got, "\n") != 1 {
		t.Errorf("log %q, want no new line after Redis took them", got)
	}
}

type lockedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *lockedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *lockedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}
