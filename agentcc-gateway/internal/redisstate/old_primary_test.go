package redisstate

import (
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
