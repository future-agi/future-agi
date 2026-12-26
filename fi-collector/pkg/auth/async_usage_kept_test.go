package auth

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

// keptUsageRig is a collector's usage worker beside a Redis that can go away.
func keptUsageRig(t *testing.T) (*UsageEmitter, *redis.Client, *miniredis.Miniredis, *bytes.Buffer) {
	t.Helper()
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr(), MaxRetries: -1})
	t.Cleanup(func() { _ = rdb.Close() })
	setTracingMode(t, rdb, "org", "storage")
	logs := &lockedLog{}
	u := NewBufferedUsageEmitter(rdb, nil, slog.New(slog.NewJSONHandler(logs, nil)), 0)
	t.Cleanup(u.Close)
	return u, rdb, mr, &logs.buf
}

// streamAmounts is how often each amount stands in the stream, and how many
// different events there are.
func streamAmounts(t *testing.T, rdb *redis.Client) (amounts map[string]int, events int) {
	t.Helper()
	entries, err := rdb.XRange(context.Background(), usageStreamKey, "-", "+").Result()
	if err != nil {
		t.Fatal(err)
	}
	ids := map[string]bool{}
	amounts = map[string]int{}
	for _, entry := range entries {
		ids[entry.Values["event_id"].(string)] = true
		amounts[entry.Values["amount"].(string)]++
	}
	return amounts, len(ids)
}

func longWait(t *testing.T, cond func() bool) {
	t.Helper()
	for deadline := time.Now().Add(20 * time.Second); !cond(); time.Sleep(5 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("condition not reached")
		}
	}
}

func TestUsageIsSentAgainWhenRedisIsBack(t *testing.T) {
	u, rdb, mr, _ := keptUsageRig(t)
	send := func(from, to int64) {
		for bytes := from; bytes < to; bytes++ {
			u.EmitIngestion("org", 1, 1, bytes, "")
		}
	}
	send(1, 11)
	longWait(t, func() bool { return u.UsageSnapshot().Written == 10 })
	mr.Close()
	send(11, 600)
	longWait(t, func() bool { return u.UsageSnapshot().Kept == 589 })
	if s := u.UsageSnapshot(); s.Failed != 0 || s.Dropped != 0 {
		t.Fatalf("while Redis is away: %+v", s)
	}
	if err := mr.Restart(); err != nil {
		t.Fatal(err)
	}
	longWait(t, func() bool { return u.UsageSnapshot().Written == 599 })
	send(600, 611)
	longWait(t, func() bool { return u.UsageSnapshot().Written == 610 })

	amounts, events := streamAmounts(t, rdb)
	if len(amounts) != 610 || events != 610 {
		t.Fatalf("%d amounts and %d events are in the stream, want 610 of both", len(amounts), events)
	}
	if s := u.UsageSnapshot(); s.Kept != 0 || s.Failed != 0 || s.Dropped != 0 {
		t.Fatalf("afterwards: %+v", s)
	}
}

// The bytes of an organization count for its monthly cap. Those of an event that
// came while Redis was away are added once, with the event.
func TestTheByteCounterOfKeptUsage(t *testing.T) {
	u, rdb, mr, _ := keptUsageRig(t)
	mr.Close()
	u.EmitIngestion("org", 1, 1, 1_000, "") // its write fails, and that of its bytes
	longWait(t, func() bool { return u.UsageSnapshot().Kept == 1 })
	claim := testClaim()
	u.EmitIngestion("org", 1, 1, 20, "")
	u.EmitIngestionClaimed("org", 1, 1, 3, "trace", claim)
	longWait(t, func() bool { return u.UsageSnapshot().Kept == 3 })
	if err := mr.Restart(); err != nil {
		t.Fatal(err)
	}
	longWait(t, func() bool { return u.UsageSnapshot().Written == 3 })
	u.Close()

	counted, err := rdb.Get(context.Background(), ObserveIngestKey("org", time.Now().UTC())).Int()
	if err != nil || counted != 23 {
		t.Fatalf("%d bytes are counted (%v), want 23", counted, err)
	}
	if _, events := streamAmounts(t, rdb); events != 3 {
		t.Fatalf("%d events are in the stream, want 3", events)
	}
	if n := rdb.Exists(context.Background(), claim.key("org", billingEventID("trace"))).Val(); n != 1 {
		t.Fatal("the claimed event has no claim")
	}
}

// answersLost lets a write through and loses its answer, once.
type answersLost struct {
	redis.Hook
	left atomic.Int32
}

func (h *answersLost) DialHook(next redis.DialHook) redis.DialHook          { return next }
func (h *answersLost) ProcessHook(next redis.ProcessHook) redis.ProcessHook { return next }
func (h *answersLost) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		err := next(ctx, cmds)
		if cmds[0].Name() == "xadd" && h.left.Add(-1) >= 0 {
			err = errors.New("connection reset by peer")
			for _, cmd := range cmds {
				cmd.SetErr(err)
			}
		}
		return err
	}
}

func TestUsageThatRedisTookIsSentAgainUnderTheSameID(t *testing.T) {
	u, rdb, _, _ := keptUsageRig(t)
	lost := &answersLost{}
	lost.left.Store(1)
	rdb.AddHook(lost)

	u.EmitIngestion("org", 1, 1, 100, "") // no key of its own: a new id for each event

	longWait(t, func() bool { return u.UsageSnapshot().Written == 1 })
	amounts, events := streamAmounts(t, rdb)
	if amounts["100"] != 2 || events != 1 {
		t.Fatalf("%d entries of %d events, want 2 of 1: the consumer counts an event once", amounts["100"], events)
	}
}

// What Redis refuses while it takes the rest is not held for ever, and holds up
// nothing.
func TestOneEventThatRedisRefuses(t *testing.T) {
	u, rdb, _, _ := keptUsageRig(t)
	started, release := make(chan struct{}), make(chan struct{})
	u.submit(func() map[string]any { close(started); <-release; return nil })
	<-started
	u.submit(func() map[string]any { return map[string]any{} }) // an XADD without fields
	u.EmitIngestion("org", 1, 1, 1, "")
	close(release)
	longWait(t, func() bool { s := u.UsageSnapshot(); return s.Written == 1 && s.Kept == 1 })

	sent := uint64(1)
	for u.UsageSnapshot().Failed == 0 {
		sent++
		u.EmitIngestion("org", 1, 1, int64(sent), "")
		longWait(t, func() bool { return u.UsageSnapshot().Written == sent })
		if sent > 5_000 {
			t.Fatalf("it is still held: %+v", u.UsageSnapshot())
		}
		time.Sleep(5 * time.Millisecond)
	}
	if s := u.UsageSnapshot(); s.Failed != 1 || s.Kept != 0 || s.Dropped != 0 {
		t.Fatalf("afterwards: %+v", s)
	}
	if _, events := streamAmounts(t, rdb); uint64(events) != sent {
		t.Fatalf("%d events are in the stream, want %d", events, sent)
	}
}

func TestKeptUsageHasALimit(t *testing.T) {
	u, rdb, mr, logs := keptUsageRig(t)
	mr.Close()
	const more = 50
	for i := range maxKeptUsage + more {
		u.EmitIngestion("org", 1, 1, int64(i+1), "")
		if i%500 == 0 {
			longWait(t, func() bool { return u.UsageSnapshot().Queued == 0 })
		}
	}
	longWait(t, func() bool { return u.UsageSnapshot().Dropped == more })
	if s := u.UsageSnapshot(); s.Kept != maxKeptUsage || s.Failed != 0 {
		t.Fatalf("while Redis is away: %+v", s)
	}
	if err := mr.Restart(); err != nil {
		t.Fatal(err)
	}
	longWait(t, func() bool { return u.UsageSnapshot().Written == maxKeptUsage })
	u.Close()
	if _, events := streamAmounts(t, rdb); events != maxKeptUsage {
		t.Fatalf("%d events are in the stream, want %d", events, maxKeptUsage)
	}
	if lines := usageLossLines(t, logs.Bytes()); len(lines) != 1 || lines[0]["dropped_total"] != float64(more) {
		t.Fatalf("usage loss lines: %v", lines)
	}
}

func TestKeptUsageAtTheEnd(t *testing.T) {
	for _, back := range []bool{true, false} {
		t.Run(fmt.Sprintf("Redis is back %v", back), func(t *testing.T) {
			u, rdb, mr, logs := keptUsageRig(t)
			mr.Close()
			u.EmitIngestion("org", 1, 1, 1, "")
			longWait(t, func() bool { return u.UsageSnapshot().Kept == 1 })
			u.EmitIngestion("org", 1, 1, 2, "")
			u.EmitIngestionClaimed("org", 1, 1, 3, "trace", testClaim())
			if back {
				if err := mr.Restart(); err != nil {
					t.Fatal(err)
				}
			}
			start := time.Now()
			u.Close()
			if took := time.Since(start); took > 7*time.Second {
				t.Errorf("Close took %s", took)
			}
			got, want := u.UsageSnapshot(), UsageSnapshot{Written: 3}
			if !back {
				want = UsageSnapshot{Failed: 3, ClaimedFailedBatch: 1}
			}
			if got != want {
				t.Fatalf("at the end %+v, want %+v", got, want)
			}
			if back {
				if _, events := streamAmounts(t, rdb); events != 3 {
					t.Fatalf("%d events are in the stream, want 3", events)
				}
				return
			}
			if lines := usageLossLines(t, logs.Bytes()); len(lines) != 2 || lines[0]["failed_total"] != float64(3) {
				t.Fatalf("usage loss lines: %v", lines)
			}
		})
	}
}
