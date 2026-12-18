package tenant

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

// Tests here swap periodicClock and http.DefaultTransport, which are process
// globals: none of them may use t.Parallel.
//
// FA-6: the key-sync bound as a contract number, measured.
//
// GATEWAY_KEY_SYNC_INTERVAL_MAX_MS_R21C (config.KeySyncContractMaxMS, 90 s) is
// the longest from the control plane's revoke answer to EVERY replica refusing
// the key. Replicas share one fake control plane, each runs the real periodic
// sync (runPeriodicSync) on its own tick phase, and time is virtual: the test
// advances a clock, so no case sleeps. The key is accepted right after the
// revoke (so the test measures a sync, not a push) and refused only once that
// replica's sync has applied the list that no longer holds it.

const syncInterval = time.Minute

// bkWorld is the virtual time and the one fake control plane.
type bkWorld struct {
	t       *testing.T
	mu      sync.Mutex
	now     time.Duration // virtual time since the test began
	clocks  []*bkClock
	live    map[string]bool // key hash -> listed by the control plane
	revoked bool
	failQ   map[string][]string // admin token -> failures to serve (after the revoke)
	refused map[int]time.Duration
	// only: the org's one key has no decoy beside it, so a revoke empties the
	// list. snapshot, when set, is the 733 "snapshot" member of every answer
	// and the keys then carry a user_id, as FA's bulk endpoint lists them.
	only     bool
	snapshot string
}

type bkTimer struct {
	due    time.Duration
	period time.Duration // 0 for After
	ch     chan time.Time
}

// bkClock is one replica's view of the clock.
type bkClock struct {
	w      *bkWorld
	timers []*bkTimer
	events chan string
}

func (c *bkClock) NewTicker(d time.Duration) (<-chan time.Time, func()) {
	c.w.mu.Lock()
	defer c.w.mu.Unlock()
	tm := &bkTimer{due: c.w.now + d, period: d, ch: make(chan time.Time, 1)}
	c.timers = append(c.timers, tm)
	c.events <- "ticker"
	return tm.ch, func() {}
}

func (c *bkClock) After(d time.Duration) <-chan time.Time {
	c.w.mu.Lock()
	defer c.w.mu.Unlock()
	tm := &bkTimer{due: c.w.now + d, ch: make(chan time.Time, 1)}
	c.timers = append(c.timers, tm)
	c.events <- "armed"
	return tm.ch
}

func (c *bkClock) IterationDone() { c.events <- "done" }

func (c *bkClock) wait(want ...string) string {
	c.w.t.Helper()
	for {
		select {
		case e := <-c.events:
			for _, w := range want {
				if e == w {
					return e
				}
			}
		case <-time.After(10 * time.Second):
			c.w.t.Fatalf("the periodic sync did not reach %v", want)
		}
	}
}

// advanceTo moves virtual time to target, firing each due timer in order and
// letting that replica's sync run to its next wait.
func (w *bkWorld) advanceTo(target time.Duration, observe func()) {
	w.t.Helper()
	for {
		w.mu.Lock()
		var best *bkTimer
		var owner *bkClock
		for _, c := range w.clocks {
			for _, tm := range c.timers {
				if tm.due <= target && (best == nil || tm.due < best.due) {
					best, owner = tm, c
				}
			}
		}
		if best == nil {
			if target > w.now {
				w.now = target
			}
			w.mu.Unlock()
			return
		}
		if best.due > w.now {
			w.now = best.due
		}
		if best.period > 0 {
			best.due += best.period
		} else {
			for i, tm := range owner.timers {
				if tm == best {
					owner.timers = append(owner.timers[:i], owner.timers[i+1:]...)
					break
				}
			}
		}
		w.mu.Unlock()
		best.ch <- time.Time{}
		owner.wait("done", "armed")
		observe()
	}
}

func (w *bkWorld) burn(d time.Duration) {
	w.mu.Lock()
	w.now += d
	w.mu.Unlock()
}

// RoundTrip is the control plane: the key list and the org list.
func (w *bkWorld) RoundTrip(req *http.Request) (*http.Response, error) {
	reply := func(status int, body string) (*http.Response, error) {
		return &http.Response{StatusCode: status, Body: io.NopCloser(strings.NewReader(body)),
			Header: http.Header{}, Request: req}, nil
	}
	if req.URL.Path != "/agentcc/api-keys/bulk/" {
		return reply(200, `{"status":true,"result":{}}`)
	}
	token := strings.TrimPrefix(req.Header.Get("Authorization"), "Bearer ")
	w.mu.Lock()
	var fail string
	if q := w.failQ[token]; w.revoked && len(q) > 0 {
		fail, w.failQ[token] = q[0], q[1:]
	}
	// A second key stays listed, so the revoked one is dropped by a list that
	// is not empty (an empty, non-authoritative list keeps every key).
	meta := `{"org_id":"org-a"}`
	suffix := ""
	if w.snapshot != "" {
		meta = `{"org_id":"org-a","user_id":"user-a"}`
		suffix = `,"snapshot":` + w.snapshot
	}
	var keys []string
	if !w.only {
		keys = append(keys, `{"id":"key_decoy","key_hash":"`+auth.HashKey("sk-agentcc-SYNTHETIC-fa6-decoy")+`","name":"decoy","metadata":`+meta+`}`)
	}
	for hash := range w.live {
		if w.live[hash] {
			keys = append(keys, `{"id":"key_grant","key_hash":"`+hash+`","name":"grant","metadata":`+meta+`}`)
		}
	}
	w.mu.Unlock()
	switch fail {
	case "timeout": // the fetch ran to its 15 s timeout
		w.burn(15 * time.Second)
		return nil, errors.New("context deadline exceeded")
	case "http500":
		return reply(500, `{}`)
	}
	return reply(200, `{"status":true,"result":[`+strings.Join(keys, ",")+`]`+suffix+`}`)
}

type bkScenario struct {
	name     string
	t0       time.Duration // the revoke, in virtual time
	fail     map[int][]string
	boundMS  int64
	wantLate bool
	only     bool
	snapshot string
}

// runBound runs three replicas (ticks 20 s apart) against one control plane,
// revokes the key at s.t0, and returns each replica's time to refuse it.
func runBound(t *testing.T, s bkScenario) []time.Duration {
	t.Helper()
	took, ok := measureBound(t, s)
	if !ok {
		t.Fatalf("a replica never refused the revoked key")
	}
	return took
}

// measureBound is runBound, but reports false instead of failing when a
// replica still accepts the key ten minutes after the revoke (took is then
// -1 for it).
func measureBound(t *testing.T, s bkScenario) ([]time.Duration, bool) {
	t.Helper()
	rawKey := "sk-agentcc-SYNTHETIC-fa6-grant-key"
	hash := auth.HashKey(rawKey)
	w := &bkWorld{t: t, live: map[string]bool{hash: true}, failQ: map[string][]string{}, refused: map[int]time.Duration{}, only: s.only, snapshot: s.snapshot}
	orig := http.DefaultTransport
	http.DefaultTransport = w
	origClock := periodicClock
	ctx, cancel := context.WithCancel(context.Background())
	var done sync.WaitGroup
	t.Cleanup(func() {
		cancel()
		done.Wait()
		http.DefaultTransport = orig
		periodicClock = origClock
	})

	const replicas = 3
	stores := make([]*auth.KeyStore, replicas)
	for i := 0; i < replicas; i++ {
		token := "tok-" + string(rune('a'+i))
		w.failQ[token] = s.fail[i]
		stores[i] = auth.NewKeyStore(config.AuthConfig{Enabled: true}, true)
		if err := auth.SyncKeysFromControlPlane(ctx, "http://control-plane.invalid", token, stores[i]); err != nil {
			t.Fatalf("replica %d first sync: %v", i, err)
		}
		if stores[i].Authenticate(rawKey) == nil {
			t.Fatalf("replica %d does not hold the key before the revoke", i)
		}
		c := &bkClock{w: w, events: make(chan string, 64)}
		w.clocks = append(w.clocks, c)
		periodicClock = c
		done.Add(1)
		go func(i int, token string) {
			defer done.Done()
			runPeriodicSync(ctx, syncInterval, "http://control-plane.invalid", token, NewStore(), stores[i], nil)
		}(i, token)
		c.wait("ticker")
		w.advanceTo(w.now+20*time.Second, func() {})
	}

	observe := func() {
		for i, ks := range stores {
			if _, seen := w.refused[i]; !seen && w.revoked && ks.Authenticate(rawKey) == nil {
				w.refused[i] = w.now
			}
		}
	}
	w.advanceTo(s.t0, observe)
	w.mu.Lock()
	w.live[hash] = false
	w.revoked = true
	t0 := w.now
	w.mu.Unlock()
	for i, ks := range stores {
		if ks.Authenticate(rawKey) == nil {
			t.Fatalf("replica %d refuses the key at the revoke: the test would measure a push, not a sync", i)
		}
	}
	w.advanceTo(t0+10*time.Minute, observe)

	took := make([]time.Duration, replicas)
	all := true
	for i := range took {
		at, ok := w.refused[i]
		if !ok {
			took[i], all = -1, false
			continue
		}
		took[i] = at - t0
	}
	return took, all
}

func TestRevokedKeyIsRefusedOnEveryReplicaWithinTheContractBound(t *testing.T) {
	bound := time.Duration(config.KeySyncContractMaxMS) * time.Millisecond
	if bound != 90*time.Second {
		t.Fatalf("contract bound = %v, want 90s", bound)
	}
	// Replica ticks are at 60k, 20+60k and 40+60k seconds: revoke just after
	// each replica's tick in turn, so each is the worst case once.
	for _, off := range []int{1, 21, 41, 59} {
		t.Run(fmt.Sprintf("%ds", off), func(t *testing.T) {
			took := runBound(t, bkScenario{t0: 120*time.Second + time.Duration(off)*time.Second})
			for i, d := range took {
				t.Logf("replica %d refused %v after the revoke", i, d)
				if d > bound {
					t.Errorf("replica %d refused the key %v after the revoke, want <= %v", i, d, bound)
				}
			}
		})
	}
}

// A failed or timed-out fetch must not push acceptance past the bound: the
// replica whose next fetch fails tries again before its next tick.
func TestOneFailedKeyFetchStaysWithinTheContractBound(t *testing.T) {
	bound := time.Duration(config.KeySyncContractMaxMS) * time.Millisecond
	for _, kind := range []string{"timeout", "http500"} {
		t.Run(kind, func(t *testing.T) {
			// Replica 0 ticks at 60k s: the revoke follows its 120 s fetch, so
			// the 180 s fetch is the one that fails.
			took := runBound(t, bkScenario{t0: 120*time.Second + time.Millisecond, fail: map[int][]string{0: {kind}}})
			for i, d := range took {
				t.Logf("%s: replica %d refused %v after the revoke", kind, i, d)
				if d > bound {
					t.Errorf("replica %d refused the key %v after the revoke with one %s fetch, want <= %v", i, d, kind, bound)
				}
			}
		})
	}
}

// Two failed fetches in a row cannot be bounded by a retry: the replica
// cannot learn of the revoke until the control plane answers. The stated bound
// then is the next tick: two intervals and one fetch timeout.
func TestTwoFailedKeyFetchesInARowWaitForTheNextTick(t *testing.T) {
	limit := 2*syncInterval + 15*time.Second
	took := runBound(t, bkScenario{t0: 120*time.Second + time.Millisecond, fail: map[int][]string{0: {"timeout", "http500"}}})
	t.Logf("replica 0 refused %v after the revoke", took[0])
	// The revoke follows the 120 s fetch by 1 ms, so the wait is 120 s less 1 ms.
	if want := 120*time.Second - time.Millisecond; took[0] != want {
		t.Errorf("replica 0 refused the key %v after the revoke, want the measured %v", took[0], want)
	}
	if took[0] > limit {
		t.Errorf("replica 0 refused the key %v after the revoke, want <= %v", took[0], limit)
	}
}

// Revoking an org's LAST key empties the list. FA's bulk endpoint answers that
// as an authoritative snapshot (complete, issued_ever > 0), and every replica
// must then refuse the key within the bound; a non-authoritative empty list is
// the 733 "keep" behaviour and must keep it.
func TestRevokingAnOrgsLastKeyIsRefusedWithinTheBound(t *testing.T) {
	bound := time.Duration(config.KeySyncContractMaxMS) * time.Millisecond
	t.Run("authoritative", func(t *testing.T) {
		took := runBound(t, bkScenario{t0: 120*time.Second + time.Second, only: true,
			snapshot: `{"complete":true,"issued_ever":1}`})
		for i, d := range took {
			t.Logf("replica %d refused %v after the revoke", i, d)
			if d > bound {
				t.Errorf("replica %d refused the last key %v after the revoke, want <= %v", i, d, bound)
			}
		}
	})
	t.Run("non-authoritative empty list keeps the key", func(t *testing.T) {
		took, all := measureBound(t, bkScenario{t0: 120*time.Second + time.Second, only: true,
			snapshot: `{"complete":false,"issued_ever":1}`})
		for i, d := range took {
			if d >= 0 {
				t.Errorf("replica %d dropped the key %v after a non-authoritative empty list", i, d)
			}
		}
		if all {
			t.Errorf("every replica refused the key on a non-authoritative empty list")
		}
	})
}
