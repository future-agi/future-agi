package auth

import (
	"context"
	"log/slog"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// wantIngest checks the org's byte counter of this month and how many
// reservations are held against it.
func wantIngest(t *testing.T, rdb *redis.Client, orgID string, counted, reserved int64) {
	t.Helper()
	if n := countedBytes(t, rdb, orgID); n != counted {
		t.Fatalf("counted %d bytes, want %d", n, counted)
	}
	if n := reservedCount(t, rdb, orgID); n != reserved {
		t.Fatalf("%d reservations, want %d", n, reserved)
	}
}

func writesEvent(cmds []redis.Cmder) bool {
	return slices.ContainsFunc(cmds, func(cmd redis.Cmder) bool { return cmd.Name() == "xadd" })
}

// scriptKeys records the KEYS of every script call.
type scriptKeys struct {
	mu    sync.Mutex
	calls [][]string
}

func (h *scriptKeys) record(cmds ...redis.Cmder) {
	h.mu.Lock()
	defer h.mu.Unlock()
	for _, cmd := range cmds {
		if cmd.Name() != "eval" && cmd.Name() != "evalsha" {
			continue
		}
		args := cmd.Args() // name, script, number of keys, keys, arguments
		var keys []string
		for _, key := range args[3 : 3+args[2].(int)] {
			keys = append(keys, key.(string))
		}
		h.calls = append(h.calls, keys)
	}
}

func (h *scriptKeys) DialHook(next redis.DialHook) redis.DialHook { return next }
func (h *scriptKeys) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		h.record(cmd)
		return next(ctx, cmd)
	}
}
func (h *scriptKeys) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		h.record(cmds...)
		return next(ctx, cmds)
	}
}

// redisSlot is the Redis Cluster hash slot of a key: CRC16 (XMODEM) of its hash
// tag, or of the whole key when it has none.
func redisSlot(key string) uint16 {
	if start := strings.IndexByte(key, '{'); start >= 0 {
		if n := strings.IndexByte(key[start+1:], '}'); n > 0 {
			key = key[start+1 : start+1+n]
		}
	}
	var crc uint16
	for _, b := range []byte(key) {
		crc ^= uint16(b) << 8
		for range 8 {
			if crc&0x8000 != 0 {
				crc = crc<<1 ^ 0x1021
			} else {
				crc <<= 1
			}
		}
	}
	return crc % 16384
}

// Redis Cluster refuses a script whose keys are in different slots. Every
// script of admission and settlement keeps its keys in one.
func TestIngestScriptsKeepTheirKeysInOneSlot(t *testing.T) {
	// The example of the Redis Cluster specification.
	if got := redisSlot("123456789"); got != 0x31C3 {
		t.Fatalf("fixture: slot %#x, want 0x31C3", got)
	}
	const orgID, size = "00000000-0000-4000-8000-0000000000c1", 1000
	_, rdb, m := reservationRig(t, orgID)
	scripts := &scriptKeys{}
	rdb.AddHook(scripts)
	owner := func() UsageOwner {
		return UsageOwner{OrgID: orgID, Reservation: mustReserve(t, m, orgID, size)}
	}

	for _, u := range []*UsageEmitter{
		NewUsageEmitter(rdb, nil, slog.Default(), 0),
		NewBufferedUsageEmitter(rdb, nil, slog.Default(), 0),
	} {
		m.now = time.Now
		u.EmitIngestionFor(owner(), 1, 1, size, "plain")
		// One whose reservation is held against another month.
		m.now = func() time.Time { return time.Now().AddDate(0, 2, 0) }
		u.EmitIngestionFor(owner(), 1, 1, size, "later")
		u.Close()
	}

	scripts.mu.Lock()
	defer scripts.mu.Unlock()
	withKeys := map[int]int{}
	for _, keys := range scripts.calls {
		withKeys[len(keys)]++
		for _, key := range keys[1:] {
			if redisSlot(key) != redisSlot(keys[0]) {
				t.Errorf("one script uses %q (slot %d) and %q (slot %d)", keys[0], redisSlot(keys[0]), key, redisSlot(key))
			}
		}
	}
	if withKeys[2] == 0 || withKeys[3] == 0 {
		t.Fatalf("script calls by number of keys: %v, want reservations (2) and settlements (3)", withKeys)
	}
}

// noEntryID answers writes of events without an error, but with id where the
// entry id should be. Nothing reaches Redis.
type noEntryID struct {
	id string
	on atomic.Bool
}

func (h *noEntryID) DialHook(next redis.DialHook) redis.DialHook { return next }
func (h *noEntryID) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		if xadd, ok := cmd.(*redis.StringCmd); ok && cmd.Name() == "xadd" && h.on.Load() {
			xadd.SetVal(h.id)
			return nil
		}
		return next(ctx, cmd)
	}
}
func (h *noEntryID) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		if !h.on.Load() || !writesEvent(cmds) {
			return next(ctx, cmds)
		}
		for _, cmd := range cmds {
			if xadd, ok := cmd.(*redis.StringCmd); ok && cmd.Name() == "xadd" {
				xadd.SetVal(h.id)
			}
		}
		return nil
	}
}

// An XADD without an error and without an entry id is not a written event: its
// bytes are not counted and stay reserved, until a later try writes it.
func TestEventWithoutEntryIDIsNotCounted(t *testing.T) {
	const orgID, size = "org-settle-no-id", 5_000
	for _, id := range []string{"", " "} {
		for _, buffered := range []bool{false, true} {
			t.Run("id="+strconv.Quote(id)+" buffered="+strconv.FormatBool(buffered), func(t *testing.T) {
				mr, rdb, m := reservationRig(t, orgID)
				unconfirmed := &noEntryID{id: id}
				unconfirmed.on.Store(true)
				rdb.AddHook(unconfirmed)
				u := NewUsageEmitter(rdb, nil, slog.Default(), 0)
				if buffered {
					u = NewBufferedUsageEmitter(rdb, nil, slog.Default(), 0)
				}

				owner := UsageOwner{OrgID: orgID, Reservation: mustReserve(t, m, orgID, size)}
				u.EmitIngestionFor(owner, 1, 1, size, "unconfirmed")
				if buffered {
					waitFor(t, func() bool { return u.UsageSnapshot().Kept == 1 })
				}
				wantIngest(t, rdb, orgID, 0, 1)
				if s := u.UsageSnapshot(); s.Written != 0 || mr.Exists(usageStreamKey) {
					t.Fatalf("usage snapshot=%+v, want nothing written", s)
				}

				unconfirmed.on.Store(false)
				u.Close() // tries what is kept once more
				if buffered {
					wantIngest(t, rdb, orgID, size, 0)
				}
			})
		}
	}
}
