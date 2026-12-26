package redisstate

import (
	"bytes"
	"log/slog"
	"math"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

func TestConnectionsToTheOldPrimaryAreNotUsedAgain(t *testing.T) {
	write := func(f *faultyRedis) error {
		return f.Do(func(rdb redis.UniversalClient) error {
			return rdb.Eval(bg, "return redis.call('SET', KEYS[1], '1', 'PX', 60000)", []string{f.prefix + "written"}).Err()
		})
	}
	t.Run("a call", func(t *testing.T) {
		f := newFaultyRedis(t)
		f.openConnections(t, 10)
		f.failover()
		if err := write(f); err != nil {
			t.Fatalf("the first write after a handover: %v", err)
		}
		if got := f.refused.Load(); got != 1 {
			t.Errorf("%d connections to the old primary were tried, want 1", got)
		}
	})
	t.Run("the probe of an open breaker", func(t *testing.T) {
		f := newFaultyRedis(t)
		f.openConnections(t, 10)
		f.breaker.openNow()
		f.failover()
		endCooldown(f.Client)
		if err := write(f); err != nil || f.breaker.failures.Load() != 0 {
			t.Fatalf("the first probe after a handover: %v, %d failures", err, f.breaker.failures.Load())
		}
	})
	t.Run("a connection in use is not cut off", func(t *testing.T) {
		f := newFaultyRedis(t)
		inUse := f.Redis().(*redis.Client).Conn()
		t.Cleanup(func() { inUse.Close() })
		if err := inUse.Ping(bg).Err(); err != nil {
			t.Fatal(err)
		}
		f.openConnections(t, 3)
		f.failover()
		if err := write(f); err != nil {
			t.Fatal(err)
		}
		opened := f.opened.Load()
		if err := inUse.Ping(bg).Err(); err != nil || f.opened.Load() != opened {
			t.Fatalf("err = %v, %d new connections", err, f.opened.Load()-opened)
		}
	})
	t.Run("a connection made after the handover stays", func(t *testing.T) {
		f := newFaultyRedis(t)
		f.openConnections(t, 3)
		f.failover()
		for range 3 {
			if err := write(f); err != nil {
				t.Fatal(err)
			}
		}
		if opened, refused := f.opened.Load(), f.refused.Load(); opened != 4 || refused != 1 {
			t.Fatalf("%d connections and %d refused writes, want 4 and 1", opened, refused)
		}
	})
	t.Run("a stored value that reads like the answer", func(t *testing.T) {
		f := newFaultyRedis(t)
		f.openConnections(t, 3)
		opened := f.opened.Load()
		if err := f.Redis().Set(bg, f.prefix+"value", "-READONLY You can't write", time.Minute).Err(); err != nil {
			t.Fatal(err)
		}
		for range 3 {
			if err := f.Redis().Get(bg, f.prefix+"value").Err(); err != nil {
				t.Fatal(err)
			}
		}
		if got := f.opened.Load(); got != opened {
			t.Fatalf("%d new connections", got-opened)
		}
	})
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
		_ = f.Do(func(redis.UniversalClient) error {
			return replyError("READONLY You can't write against a read only replica.")
		})
	}
	if try(); said() != 1 {
		t.Fatalf("said %d times within a minute", said())
	}
	lastReplicaWarn.Add(-int64(time.Minute))
	if try(); said() != 2 {
		t.Fatalf("said %d times after a minute, want 2", said())
	}
}
