package redisstate

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/redis/go-redis/v9"
)

// The breaker can open between the check in run and the command. Such a command
// is not sent either.
func TestCommandThatFindsTheBreakerOpenIsNotSent(t *testing.T) {
	client := &Client{rdb: redis.NewClient(&redis.Options{Addr: "127.0.0.1:1"}), breaker: newCircuitBreaker(3, time.Minute)}
	t.Cleanup(func() { _ = client.Close() })
	client.breaker.openNow()
	client.breaker.openedAt.Store(0) // the check finds no cooldown, the command does not pass
	s := NewManagedCreditStore(client, "test:not-sent:")
	if _, err := s.Reserve(bg, "org", "r", 1, time.Minute, billing.ReserveNew); !errors.Is(err, billing.ErrNotSent) {
		t.Fatalf("%v, want ErrNotSent", err)
	}
}

// afterReserve calls do when Redis has taken an owned hold.
type afterReserve struct{ do func() }

func (h afterReserve) DialHook(next redis.DialHook) redis.DialHook { return next }
func (h afterReserve) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}
func (h afterReserve) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		err := next(ctx, cmd)
		if args := cmd.Args(); err == nil && cmd.Name() == "evalsha" && args[1] == ownedReserveScript.Hash() {
			h.do()
		}
		return err
	}
}

// An owned hold reads the catalogue once more after Redis took it. When that
// read is not sent, the hold is there all the same.
func TestOwnedHoldWithoutItsLastCheckWasSent(t *testing.T) {
	s, rdb, _ := managedTestStore(t)
	mustGrant(t, s, "org-owned", 10_000, 1, 0)
	if err := ownedReserveScript.Load(bg, rdb).Err(); err != nil {
		t.Fatal(err)
	}
	connected := s.client
	rdb.AddHook(afterReserve{func() {
		away := &Client{rdb: connected.rdb, breaker: newCircuitBreaker(3, time.Minute)}
		away.breaker.openNow()
		s.client = away
	}})
	_, err := s.ReserveOwned(bg, "org-owned", "r", "r.1", "synthetic/token", 200, time.Hour, billing.ReserveNew, true, billing.Settlement{})
	s.client = connected
	if !errors.Is(err, billing.ErrUnavailable) || errors.Is(err, billing.ErrNotSent) {
		t.Errorf("%v, want ErrUnavailable and not ErrNotSent", err)
	}
	if a, err := s.Account(bg, "org-owned"); err != nil || a.HeldMicros != 200 {
		t.Errorf("%d held, %v; want 200", a.HeldMicros, err)
	}
}
