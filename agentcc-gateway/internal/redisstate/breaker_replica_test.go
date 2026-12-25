package redisstate

import (
	"errors"
	"math"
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
		c.askRedis(c.breaker.openedAt.Load())
		askingEnds(t, c)
		if !c.breaker.tripped() {
			t.Fatalf("%s: the answer to a PING closed it", name)
		}
	}

	f.failover() // the address leads to the new primary now
	for name, c := range map[string]*Client{"the client": f.Client, "one with a breaker of its own": own} {
		endCooldown(c)
		if err := read(c); !errors.Is(err, redis.Nil) || !c.Available() {
			t.Fatalf("%s: a read when Redis takes writes again: %v, available = %v", name, err, c.Available())
		}
	}
	if left := f.Redis().PTTL(bg, writeCheckKey).Val(); left <= 0 || left > time.Minute {
		t.Errorf("the key of the check stays for %v, want at most a minute", left)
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
	if o.readOnly(3); o.old.Load() != 0 {
		t.Fatalf("connections up to %d are dropped, although the first one works", o.old.Load())
	}
	if o.readOnly(4); o.old.Load() != 4 {
		t.Fatalf("connections up to %d are dropped, want 4: nothing was accepted since the fourth one was made", o.old.Load())
	}
	o.made.Add(1)
	if o.readOnly(5); o.old.Load() != 4 {
		t.Fatal("a connection made after the first refusal drops the others at once again")
	}
	o.refused = time.Now().Add(-oldPrimaryRest)
	if o.readOnly(5); o.old.Load() != 5 {
		t.Fatal("after the rest it does not drop them")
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
