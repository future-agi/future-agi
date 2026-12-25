package redisstate

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"math"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// An old primary answers reads. When it no longer hears from the new one, they can be
// out of date, so none of them ends the refusal that its READONLY began: only a write
// that is accepted does.
func TestOnlyAWriteClosesABreakerThatAReplicaOpened(t *testing.T) {
	f := newFaultyRedis(t)
	read := func(c *Client) error {
		return c.Do(func(rdb redis.UniversalClient) error { return rdb.Get(bg, f.prefix+"nothing").Err() })
	}
	f.demoted.Store(math.MaxInt64) // the address still leads to the old primary
	for f.Available() {
		_ = f.Do(func(rdb redis.UniversalClient) error { return rdb.Set(bg, f.prefix+"written", 1, time.Minute).Err() })
	}
	own := f.WithOwnBreaker()
	for name, c := range map[string]*Client{"the client": f.Client, "one with a breaker of its own": own} {
		for _, want := range []time.Duration{time.Second, 2 * time.Second} {
			requireCooldown(t, c, want)
			if err := read(c); !errors.Is(err, ErrCircuitOpen) || c.Available() {
				t.Fatalf("%s: a read after the cooldown: %v, available = %v", name, err, c.Available())
			}
		}
		if c.breaker.record(nil); !c.breaker.tripped() {
			t.Fatalf("%s: the late answer to a read closed it", name)
		}
		endCooldown(c)
		_ = c.Do(func(rdb redis.UniversalClient) error { return get(endedCaller(), rdb) })
		askingEnds(t, c)
		if !c.breaker.tripped() {
			t.Fatalf("%s: a try whose caller had left closed it", name)
		}
	}

	f.failover() // the address leads to the new primary now
	f.Client.prefix = f.prefix
	for name, c := range map[string]*Client{"the client": f.Client, "one with a breaker of its own": own} {
		endCooldown(c)
		if err := read(c); !errors.Is(err, redis.Nil) || !c.Available() {
			t.Fatalf("%s: a read when Redis takes writes again: %v, available = %v", name, err, c.Available())
		}
	}
	for _, prefix := range []string{f.prefix, defaultPrefix} {
		if left := f.Redis().PTTL(bg, prefix+writeCheckKey).Val(); left <= 0 || left > time.Minute {
			t.Errorf("the key of the check stays for %v after %q, want at most a minute", left, prefix)
		}
	}
}

// A connection that was in use when Redis handed over still leads to the old primary. It
// is not used for a read once a write went over a newer one.
func TestNoReadGoesToTheOldPrimaryAfterAHandover(t *testing.T) {
	f := newFaultyRedis(t)
	f.openConnections(t, 3)
	inUse := f.Redis().(*redis.Client).Conn()
	if err := inUse.Ping(bg).Err(); err != nil {
		t.Fatal(err)
	}
	f.failover()
	f.breaker.openNow()
	f.breaker.replica.Store(true)
	endCooldown(f.Client)
	read := func() error {
		return f.Do(func(rdb redis.UniversalClient) error { return rdb.Get(bg, f.prefix+"nothing").Err() })
	}
	if err := read(); !errors.Is(err, redis.Nil) || !f.Available() {
		t.Fatalf("the first call: %v, available = %v", err, f.Available())
	}
	inUse.Close() // back in the pool, as the one that was used last
	for range 5 {
		if err := read(); !errors.Is(err, redis.Nil) {
			t.Fatal(err)
		}
	}
	if got := f.stale.Load(); got != 0 {
		t.Errorf("the old primary answered %d reads", got)
	}
}

// An address that leads to the primary and to a replica in turn costs a few connections
// until the pool has those that work, with scripts and with plain writes.
func TestAnAddressWithAReplicaBehindItSettles(t *testing.T) {
	for name, write := range map[string]func(redis.UniversalClient, string) error{
		"plain writes": func(rdb redis.UniversalClient, key string) error { return rdb.Set(bg, key, 1, time.Minute).Err() },
		"scripts": func(rdb redis.UniversalClient, key string) error {
			return rdb.Eval(bg, "return redis.call('SET', KEYS[1], '1', 'PX', 60000)", []string{key}).Err()
		},
	} {
		t.Run(name, func(t *testing.T) {
			f := newFaultyRedis(t)
			f.mixed.Store(true)
			var all sync.WaitGroup
			for range 10 {
				all.Go(func() {
					for range 200 {
						_ = write(f.Redis(), f.prefix+"written")
					}
				})
			}
			all.Wait()
			if opened := f.opened.Load(); opened > 60 {
				t.Errorf("2000 writes on 10 connections needed %d connections", opened)
			}
		})
	}
}

// A connection that is refused drops no older one that had a write accepted since.
func TestARefusedConnectionSparesThoseThatWork(t *testing.T) {
	o := &connOrder{open: map[*orderedConn]struct{}{}}
	conns := make([]*orderedConn, 4)
	for i := range conns {
		conns[i] = &orderedConn{order: o, number: o.made.Add(1)}
		o.open[conns[i]] = struct{}{}
	}
	conns[0].wrote.Store(3) // accepted when the third one was there
	if o.readOnly(conns[2]); o.old.Load() != 0 {
		t.Fatalf("connections up to %d are dropped, although the first one works", o.old.Load())
	}
	if o.readOnly(conns[3]); o.old.Load() != 4 {
		t.Fatalf("connections up to %d are dropped, want 4: nothing was accepted since the fourth one was made", o.old.Load())
	}
	fifth := &orderedConn{order: o, number: o.made.Add(1)}
	if o.readOnly(fifth); o.old.Load() != 4 {
		t.Fatal("a connection made after the first refusal drops the others at once again")
	}
	o.refused = time.Now().Add(-oldPrimaryRest)
	if o.readOnly(fifth); o.old.Load() != 5 {
		t.Fatal("after the rest it does not drop them")
	}
	// One that had a write accepted itself led to a primary, and so did the older ones.
	conns[3].wrote.Store(6)
	sixth := &orderedConn{order: o, number: o.made.Add(1)}
	sixth.wrote.Store(6)
	o.refused = time.Time{}
	if o.readOnly(sixth); o.old.Load() != 6 {
		t.Fatalf("connections up to %d are dropped after a handover, want 6", o.old.Load())
	}
}

func TestCommandName(t *testing.T) {
	for sent, want := range map[string]string{
		"*3\r\n$3\r\nset\r\n$1\r\na\r\n$1\r\n1\r\n": "set", "*2\r\n$4\r\nINCR\r\n$1\r\na\r\n": "incr", "*1\r\n$4\r\nping\r\n": "ping", "": "", "set a 1\r\n": "", "*1\r\n$4": "",
	} {
		if got := commandName([]byte(sent)); got != want {
			t.Errorf("%q: %q, want %q", sent, got, want)
		}
	}
}

// When the old primary went away first, lost connections open the breaker. The address can
// lead to it once more, as a replica that does not hear from the new primary. No read goes
// there, whoever asks.
func TestATryAsksTheServerWhatItIs(t *testing.T) {
	const connected = "connected"
	for name, tc := range map[string]struct {
		link           string
		noRole, noInfo bool
		served         bool
	}{
		"a replica that is cut off":               {link: "connect"},
		"one that is loading its data":            {link: "sync"},
		"cut off, and ROLE is forbidden":          {link: "connect", noRole: true},
		"a replica that follows":                  {link: connected, served: true},
		"one that follows, and ROLE is forbidden": {link: connected, noRole: true, served: true},
		"a server that says nothing":              {link: "connect", noRole: true, noInfo: true, served: true}, // as before
	} {
		t.Run(name, func(t *testing.T) {
			f := newFaultyRedis(t)
			f.openConnections(t, 3)
			f.link.Store(&tc.link)
			f.noRole.Store(tc.noRole)
			f.noInfo.Store(tc.noInfo)
			for _, c := range map[string]*Client{"the client": f.Client, "one with a breaker of its own": f.WithOwnBreaker()} {
				f.demoted.Store(math.MaxInt64)
				openWithFailures(c)
				for _, ctx := range []context.Context{bg, endedCaller()} {
					endCooldown(c)
					ran := false
					err := c.Do(func(rdb redis.UniversalClient) error { ran = true; return rdb.Get(ctx, f.prefix+"nothing").Err() })
					askingEnds(t, c)
					if ran != tc.served || c.breaker.tripped() == tc.served || tc.served == errors.Is(err, ErrCircuitOpen) {
						t.Fatalf("a try: sent %t, open %t, %v; want it served: %t", ran, c.breaker.tripped(), err, tc.served)
					}
				}
				if got := f.stale.Load(); !tc.served && got != 0 {
					t.Fatalf("the replica answered %d reads", got)
				}
				f.failover()
				endCooldown(c)
				if err := c.Do(func(rdb redis.UniversalClient) error { return rdb.Get(bg, f.prefix+"nothing").Err() }); !errors.Is(err, redis.Nil) || !c.Available() {
					t.Fatalf("a read when the address leads to the new primary: %v, available = %v", err, c.Available())
				}
			}
		})
	}
}

// Idle connections that still lead to the old primary do not cost a try each, also when
// silence had opened the breaker and not a refused write.
func TestOneTryIsEnoughForAllConnectionsToAReplica(t *testing.T) {
	f := newFaultyRedis(t)
	f.openConnections(t, 8)
	f.breaker.openNow()
	f.failover()
	endCooldown(f.Client)
	err := f.Do(func(rdb redis.UniversalClient) error { return rdb.Get(bg, f.prefix+"nothing").Err() })
	if !errors.Is(err, redis.Nil) || f.stale.Load() != 0 || !f.Available() {
		t.Fatalf("the first try: %v, %d reads from the old primary, available = %v", err, f.stale.Load(), f.Available())
	}
}

// Whatever a Redis says to the write of the check, but that it is a replica, it is a
// primary: one that is full, or whose user may not write that key.
func TestAPrimaryThatRefusesTheWriteCheckClosesTheBreaker(t *testing.T) {
	for reply, closes := range map[string]bool{
		oomReply: true,
		"NOPERM this user has no permissions to access one of the keys used as arguments":  true,
		"READONLY You can't write against a read only replica.":                            false,
		"MASTERDOWN Link with MASTER is down and replica-serve-stale-data is set to 'no'.": false,
	} {
		c, err := NewClient(Config{Address: newRefusingRedis(t, reply).addr(), Timeout: time.Second})
		if err != nil {
			t.Fatal(err)
		}
		c.breaker.openNow()
		c.breaker.replica.Store(true)
		endCooldown(c)
		err = c.Do(func(rdb redis.UniversalClient) error { return rdb.Get(bg, "nothing").Err() })
		if closes != errors.Is(err, redis.Nil) || closes == c.breaker.tripped() {
			t.Errorf("%s: %v, open %t", reply, err, c.breaker.tripped())
		}
		c.Close()
	}
}

// A refused write that Redis followed with an answer says nothing about a later outage.
func TestASuccessForgetsTheReplica(t *testing.T) {
	c := cooldownClient(t)
	c.breaker.record(errors.New("no reply of a server"))
	c.breaker.replica.Store(true)
	c.breaker.failures.Store(1)
	if c.breaker.record(nil); c.breaker.replica.Load() || c.breaker.failures.Load() != 0 {
		t.Fatalf("a replica is remembered: %t, %d failures", c.breaker.replica.Load(), c.breaker.failures.Load())
	}
}

// The list of open connections is that of the pool.
func TestClosedConnectionsLeaveTheList(t *testing.T) {
	f := newFaultyRedis(t)
	listed := func() int {
		f.Client.order.mu.Lock()
		defer f.Client.order.mu.Unlock()
		return len(f.Client.order.open)
	}
	f.openConnections(t, 6)
	f.failover()
	_ = f.Redis().Set(bg, f.prefix+"written", 1, time.Minute).Err() // drops the old ones
	f.openConnections(t, 4)
	if pool := f.Redis().PoolStats().TotalConns; listed() != int(pool) || pool > 5 {
		t.Fatalf("%d connections are listed, the pool has %d", listed(), pool)
	}
	f.Close()
	if listed() != 0 {
		t.Fatalf("%d connections are listed after Close", listed())
	}
}

// The log says why the breaker is open: when it opens, and then at most once a minute.
func TestTheLogNamesTheReplica(t *testing.T) {
	var lines bytes.Buffer
	before := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&lines, nil)))
	t.Cleanup(func() { slog.SetDefault(before) })
	f := newFaultyRedis(t)
	f.demoted.Store(math.MaxInt64)
	lastReplicaWarn.Store(0)
	said := func() int { return strings.Count(lines.String(), "read-only replica") }
	for f.Available() {
		_ = f.Do(func(rdb redis.UniversalClient) error { return rdb.Set(bg, f.prefix+"written", 1, time.Minute).Err() })
	}
	if said() != 1 || !strings.Contains(lines.String(), f.Client.address) {
		t.Fatalf("when it opens: %s", lines.String())
	}
	try := func() {
		endCooldown(f.Client)
		_ = f.Do(func(redis.UniversalClient) error { return nil })
	}
	if try(); said() != 1 {
		t.Fatalf("said %d times within a minute", said())
	}
	lastReplicaWarn.Add(-int64(time.Minute))
	if try(); said() != 2 {
		t.Fatalf("said %d times after a minute, want 2", said())
	}
}
