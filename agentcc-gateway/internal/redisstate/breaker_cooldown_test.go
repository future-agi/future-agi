package redisstate

import (
	"context"
	"errors"
	"io"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// away is a call that Redis does not answer.
func away(redis.UniversalClient) error { return io.EOF }

func openWithFailures(c *Client) {
	for !c.breaker.open() {
		_ = c.Do(away)
	}
}

// requireCooldown fails unless c's open breaker refuses calls until want is over.
func requireCooldown(t *testing.T, c *Client, want time.Duration) {
	t.Helper()
	if got := time.Duration(c.breaker.cooldown.Load()); got != want {
		t.Fatalf("cooldown %v, want %v", got, want)
	}
	c.breaker.openedAt.Store(time.Now().Add(time.Second/2 - want).UnixNano())
	if c.Available() || !errors.Is(c.Do(away), ErrCircuitOpen) {
		t.Fatalf("a call went to Redis half a second before the end of the %v", want)
	}
	endCooldown(c)
	if !c.Available() {
		t.Fatalf("no call may go to Redis after the %v", want)
	}
}

// cooldownClient has a server that answers the question of a probe, and does not say what it is.
func cooldownClient(t *testing.T) *Client {
	c := &Client{rdb: redis.NewClient(&redis.Options{Addr: newOOMRedis(t).addr()}), breaker: newRedisBreaker()}
	t.Cleanup(func() { _ = c.Close() })
	return c
}

func TestCooldownGrowsOnlyWhileRedisIsAway(t *testing.T) {
	c := cooldownClient(t)
	answers := func(redis.UniversalClient) error { return nil }
	openWithFailures(c)
	for _, want := range []time.Duration{1, 2, 4, 8, 8} {
		requireCooldown(t, c, want*time.Second)
		if err := c.Do(away); !errors.Is(err, io.EOF) {
			t.Fatalf("the probe: %v", err)
		}
	}

	t.Run("a probe that says nothing about Redis changes nothing", func(t *testing.T) {
		c := cooldownClient(t)
		openWithFailures(c)
		requireCooldown(t, c, time.Second)
		if err := c.Do(func(redis.UniversalClient) error { return errors.New("bad input") }); err == nil || c.Available() {
			t.Fatalf("err = %v, available = %v", err, c.Available())
		}
		requireCooldown(t, c, time.Second)
	})
	t.Run("a breaker that opens again soon goes on with the longer ones", func(t *testing.T) {
		c := cooldownClient(t)
		openWithFailures(c)
		for _, want := range []time.Duration{1, 2, 4, 8, 8} {
			requireCooldown(t, c, want*time.Second)
			if err := c.Do(answers); err != nil || !c.Available() {
				t.Fatalf("err = %v, available = %v", err, c.Available())
			}
			c.breaker.closedAt.Store(time.Now().Add(time.Second - longestCooldown).UnixNano())
			openWithFailures(c)
		}
	})
	t.Run("a breaker that stayed closed begins with the first one", func(t *testing.T) {
		c := cooldownClient(t)
		openWithFailures(c)
		requireCooldown(t, c, time.Second)
		_ = c.Do(away)
		requireCooldown(t, c, 2*time.Second)
		if err := c.Do(answers); err != nil {
			t.Fatal(err)
		}
		c.breaker.closedAt.Store(time.Now().Add(-longestCooldown).UnixNano())
		openWithFailures(c)
		requireCooldown(t, c, time.Second)
	})
	t.Run("a late answer leaves the cooldown as it is", func(t *testing.T) {
		c := cooldownClient(t)
		late := func() { // calls that were sent before it opened: one is answered, three fail
			c.breaker.record(nil)
			openWithFailures(c)
		}
		openWithFailures(c)
		late()
		late()
		requireCooldown(t, c, time.Second)
		_ = c.Do(answers)
		openWithFailures(c)
		late()
		requireCooldown(t, c, 2*time.Second)
	})
	t.Run("a client with a breaker of its own", func(t *testing.T) {
		c := cooldownClient(t)
		openWithFailures(c)
		own := c.WithOwnBreaker()
		requireCooldown(t, own, time.Second)
		_ = own.Do(away)
		requireCooldown(t, own, 2*time.Second)
	})
}

// A probe can take longer than the cooldown before it. No second one runs beside it,
// and the next cooldown begins when it has ended.
func TestOneProbeRunsAtATime(t *testing.T) {
	c := cooldownClient(t)
	openWithFailures(c)
	endCooldown(c)
	later := func(d time.Duration) { // as if the probe had begun d ago
		began := time.Now().Add(-d).UnixNano()
		c.breaker.openedAt.Store(began)
		c.breaker.probe.Store(began)
	}
	_ = c.Do(func(redis.UniversalClient) error {
		later(longestCooldown - time.Second)
		if c.Available() || !errors.Is(c.Do(away), ErrCircuitOpen) {
			t.Error("a second probe ran beside the first")
		}
		return nil
	})
	if !c.Available() {
		t.Fatal("the breaker is open after an answer")
	}

	openWithFailures(c)
	endCooldown(c)
	if probe, ok := c.breaker.take(); !ok || c.Available() || c.breaker.probe.Load() != probe {
		t.Fatalf("probe taken = %v, available = %v, marked as running = %v", ok, c.Available(), c.breaker.probe.Load() == probe)
	}
	later(longestCooldown) // it never ended
	if err := c.Do(func(redis.UniversalClient) error { return nil }); err != nil || !c.Available() {
		t.Fatalf("after a probe that never ended: %v, available = %v", err, c.Available())
	}
}

func TestCooldownBeginsWhenTheProbeHasEnded(t *testing.T) {
	c := cooldownClient(t)
	c.SetCooldown(500 * time.Millisecond)
	openWithFailures(c)
	endCooldown(c)
	if err := c.Do(func(redis.UniversalClient) error { time.Sleep(600 * time.Millisecond); return io.EOF }); !errors.Is(err, io.EOF) {
		t.Fatalf("the probe: %v", err)
	}
	if c.Available() {
		t.Fatal("the cooldown began with the probe, so there was none after it")
	}
}

// A probe that is taken while the question of an earlier one runs asks none of its own. It
// has ended all the same.
func TestProbeBesideARunningQuestionEnds(t *testing.T) {
	eachClient(t, Config{Timeout: time.Second}, func(t *testing.T, s *slowRedis, c *Client) {
		s.silent.Store(true)
		for range 2 {
			openForProbe(c)
			_ = c.Do(func(rdb redis.UniversalClient) error { return get(endedCaller(), rdb) })
		}
		if !c.asking.Load() {
			t.Fatal("no question under way")
		}
		if c.breaker.openedAt.Load() == c.breaker.probe.Load() {
			t.Error("the second probe still keeps the others from trying")
		}
		askingEnds(t, c)
	})
}

// A short outage ends soon after Redis is back.
func TestShortOutageEndsSoon(t *testing.T) {
	sw := newRedisSwitch(t)
	c, err := NewClient(sw.config())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = c.Close() })
	sw.setDown(true)
	for c.Available() {
		_ = c.Ping(context.Background())
	}
	sw.setDown(false)
	back := time.Now()
	for c.Ping(context.Background()) != nil {
		if time.Since(back) > 5*time.Second {
			t.Fatal("no call goes to Redis 5 s after it is back")
		}
		time.Sleep(10 * time.Millisecond)
	}
}
