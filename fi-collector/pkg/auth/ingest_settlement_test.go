package auth

import (
	"context"
	"errors"
	"log/slog"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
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
	claim := testClaim()
	owner := func() UsageOwner {
		return UsageOwner{OrgID: orgID, Reservation: mustReserve(t, m, orgID, size)}
	}

	for _, u := range []*UsageEmitter{
		NewUsageEmitter(rdb, nil, slog.Default(), 0),
		NewBufferedUsageEmitter(rdb, nil, slog.Default(), 0),
	} {
		m.now = time.Now
		u.EmitIngestionFor(owner(), 1, 1, size, "plain")
		u.EmitIngestionClaimedFor(owner(), 1, 1, size, "claimed", claim)
		u.EmitIngestionClaimedFor(owner(), 1, 1, size, "claimed", claim)
		var records []StorageUsageRecord
		for _, c := range []*BilledClaim{nil, claim, claim} {
			records = append(records, StorageUsageRecord{
				OrgID:       orgID,
				DedupKey:    "stored",
				AcceptedAt:  time.Now(),
				Properties:  StorageUsageProperties{BillingBasis: BasisRaw, RawBytes: size},
				Claim:       c,
				Reservation: owner().Reservation,
			})
		}
		for i, res := range u.EmitStorageBatch(context.Background(), records) {
			if res.Err != nil {
				t.Fatalf("record %d: %v", i, res.Err)
			}
		}
		// A duplicate whose reservation is held against another month.
		m.now = func() time.Time { return time.Now().AddDate(0, 2, 0) }
		u.EmitIngestionClaimedFor(owner(), 1, 1, size, "claimed", claim)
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
	if withKeys[2] == 0 || withKeys[3] == 0 || withKeys[4] == 0 {
		t.Fatalf("script calls by number of keys: %v, want reservations (2) and settlements without (3) and with (4) a claim", withKeys)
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

// eventAnswersLost loses the answers to writes of events. Redis executes those
// writes, unless they are unsent.
type eventAnswersLost struct {
	beforeUsageWrites
	on     atomic.Bool
	unsent bool
}

func (h *eventAnswersLost) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		if !h.on.Load() || !writesEvent(cmds) {
			return next(ctx, cmds)
		}
		if !h.unsent {
			_ = next(ctx, cmds)
		}
		err := errors.New("connection reset by peer")
		for _, cmd := range cmds {
			cmd.SetErr(err)
		}
		return err
	}
}

// failedClaimedWrites are the ways in which a claimed event's write fails and
// leaves its claim set. heal ends the failure.
var failedClaimedWrites = map[string]func(*testing.T, *redis.Client, *miniredis.Miniredis) (heal func()){
	"XADD refused": func(t *testing.T, rdb *redis.Client, mr *miniredis.Miniredis) func() {
		refuseUsageXAdds(t, rdb, mr)
		return func() { mr.Del(usageStreamKey) }
	},
	"answer lost": func(_ *testing.T, rdb *redis.Client, _ *miniredis.Miniredis) func() {
		lost := &eventAnswersLost{}
		lost.on.Store(true)
		rdb.AddHook(lost)
		return func() { lost.on.Store(false) }
	},
}

// The claim left by a failed write does not keep the worker's next try from
// counting the event's bytes, once, and from ending its reservation.
func TestKeptClaimedEventIsCountedByTheTryThatWritesIt(t *testing.T) {
	const orgID, size = "org-settle-worker", 5_000
	for name, fail := range failedClaimedWrites {
		t.Run(name, func(t *testing.T) {
			mr, rdb, m := reservationRig(t, orgID)
			claim := testClaim()
			heal := fail(t, rdb, mr)
			u := NewBufferedUsageEmitter(rdb, nil, slog.Default(), 0)
			emit := func() {
				owner := UsageOwner{OrgID: orgID, Reservation: mustReserve(t, m, orgID, size)}
				u.EmitIngestionClaimedFor(owner, 1, 2, size, "chunk", claim)
			}

			emit()
			waitFor(t, func() bool { return u.UsageSnapshot().Kept == 1 })
			if !mr.Exists(claim.key(orgID, billingEventID("chunk"))) {
				t.Fatal("fixture: the failed write must leave its claim")
			}
			wantIngest(t, rdb, orgID, 0, 1)

			heal()
			longWait(t, func() bool { return u.UsageSnapshot().Written == 1 })
			u.Close()
			wantIngest(t, rdb, orgID, size, 0)

			emit() // the same chunk sent again, written by its caller after Close
			if s := u.UsageSnapshot(); s.Written != 2 {
				t.Fatalf("usage snapshot=%+v, want the duplicate written", s)
			}
			wantIngest(t, rdb, orgID, size, 0)
		})
	}
}

// The same for a drain's storage record that is sent again. A failed record is
// not kept, so its reservation is released.
func TestStorageRecordIsCountedByTheTryThatWritesIt(t *testing.T) {
	const orgID, reserved, billed = "org-settle-storage", 1_000, 300
	for name, fail := range failedClaimedWrites {
		t.Run(name, func(t *testing.T) {
			mr, rdb, m := reservationRig(t, orgID)
			u := NewUsageEmitter(rdb, nil, slog.Default(), 0)
			record := StorageUsageRecord{
				OrgID:       orgID,
				DedupKey:    "chunk",
				AcceptedAt:  time.Now(),
				Properties:  StorageUsageProperties{BillingBasis: BasisDedupedStorage, RawBytes: reserved, StoredBytes: billed},
				Claim:       testClaim(),
				Reservation: mustReserve(t, m, orgID, reserved),
			}
			emit := func() error {
				return u.EmitStorageBatch(context.Background(), []StorageUsageRecord{record})[0].Err
			}

			heal := fail(t, rdb, mr)
			if err := emit(); err == nil {
				t.Fatal("the failed write was reported as written")
			}
			if !mr.Exists(record.Claim.key(orgID, billingEventID("chunk"))) {
				t.Fatal("fixture: the failed write must leave its claim")
			}
			wantIngest(t, rdb, orgID, 0, 0)

			heal()
			if err := emit(); err != nil {
				t.Fatal(err)
			}
			wantIngest(t, rdb, orgID, billed, 0)

			record.Reservation = mustReserve(t, m, orgID, reserved)
			if err := emit(); err != nil {
				t.Fatal(err)
			}
			wantIngest(t, rdb, orgID, billed, 0)
		})
	}
}

// claimedEmits write the claimed event "chunk" of size bytes, outside the
// worker, for a request that holds held. They do not try again.
var claimedEmits = map[string]func(u *UsageEmitter, orgID string, size int64, held *IngestReservation){
	"storage batch": func(u *UsageEmitter, orgID string, size int64, held *IngestReservation) {
		u.EmitStorageBatch(context.Background(), []StorageUsageRecord{{
			OrgID:       orgID,
			DedupKey:    "chunk",
			AcceptedAt:  time.Now(),
			Properties:  StorageUsageProperties{BillingBasis: BasisRaw, RawBytes: size},
			Claim:       testClaim(),
			Reservation: held,
		}})
	},
	"request time": func(u *UsageEmitter, orgID string, size int64, held *IngestReservation) {
		u.EmitIngestionClaimedFor(UsageOwner{OrgID: orgID, Reservation: held}, 1, 1, size, "chunk", testClaim())
	},
}

func streamLen(t *testing.T, rdb *redis.Client) int64 {
	t.Helper()
	n, err := rdb.XLen(context.Background(), usageStreamKey).Result()
	if err != nil {
		t.Fatal(err)
	}
	return n
}

// A chunk that is sent again comes in a new request with a reservation of its
// own. When it is written after two requests that failed, all three reservations
// end and the bytes are counted once. That holds when the failed requests
// released theirs, and when Redis did not get the release.
func TestRequestsThatRetryAChunkLeaveNoReservation(t *testing.T) {
	const orgID, size = "org-settle-fresh", 1_000
	for path, emit := range claimedEmits {
		for name, fail := range failedClaimedWrites {
			for _, released := range []bool{true, false} {
				t.Run(path+", "+name+", released="+strconv.FormatBool(released), func(t *testing.T) {
					mr, rdb, m := reservationRig(t, orgID)
					heal := fail(t, rdb, mr)
					lost := &settlementLost{}
					rdb.AddHook(lost)
					u := NewUsageEmitter(rdb, nil, slog.Default(), 0)

					var members []string
					for try := int64(1); try <= 2; try++ {
						held := mustReserve(t, m, orgID, size)
						members = append(members, held.member)
						if !released {
							lost.left.Store(2) // the release and its second try
						}
						emit(u, orgID, size, held)
						if released {
							wantIngest(t, rdb, orgID, 0, 0)
							continue
						}
						if left := lost.left.Load(); left != 0 {
							t.Fatalf("fixture: %d settlements were still to be lost", left)
						}
						wantIngest(t, rdb, orgID, 0, try)
					}
					if members[0] == members[1] {
						t.Fatal("fixture: the requests share a reservation")
					}

					heal()
					for range 2 { // the try that writes the event, and a duplicate
						before := streamLen(t, rdb)
						emit(u, orgID, size, mustReserve(t, m, orgID, size))
						if n := streamLen(t, rdb); n != before+1 {
							t.Fatalf("%d events, want %d", n, before+1)
						}
						wantIngest(t, rdb, orgID, size, 0)
					}
					claimKey := testClaim().key(orgID, billingEventID("chunk"))
					if mr.Exists(claimReservationsKey(ObserveIngestKey(orgID, time.Now()), claimKey)) {
						t.Fatal("the claim still notes reservations")
					}
				})
			}
		}
	}
}

// A write that Redis never got leaves no claim to note the reservation, and the
// failed request releases it.
func TestReservationOfAnUnsentEventIsReleased(t *testing.T) {
	const orgID, size = "org-settle-unsent", 1_000
	for path, emit := range claimedEmits {
		t.Run(path, func(t *testing.T) {
			mr, rdb, m := reservationRig(t, orgID)
			lost := &eventAnswersLost{unsent: true}
			lost.on.Store(true)
			rdb.AddHook(lost)
			u := NewUsageEmitter(rdb, nil, slog.Default(), 0)

			emit(u, orgID, size, mustReserve(t, m, orgID, size))
			if mr.Exists(testClaim().key(orgID, billingEventID("chunk"))) {
				t.Fatal("fixture: the write must not reach Redis")
			}
			wantIngest(t, rdb, orgID, 0, 0)

			lost.on.Store(false)
			emit(u, orgID, size, mustReserve(t, m, orgID, size))
			wantIngest(t, rdb, orgID, size, 0)
		})
	}
}

// Two requests fail on either side of the end of a month and a third one writes
// the event: it is counted in the month that the claim names, and no reservation
// is left in either.
func TestRetriesAcrossTheEndOfAMonthLeaveNoReservation(t *testing.T) {
	const orgID, size = "org-settle-months", 1_000
	december := time.Date(2026, 12, 31, 23, 59, 59, 0, time.UTC)
	january := time.Date(2027, 1, 1, 0, 0, 1, 0, time.UTC)
	for path, emit := range claimedEmits {
		t.Run(path, func(t *testing.T) {
			mr, rdb, m := reservationRig(t, orgID)
			heal := failedClaimedWrites["XADD refused"](t, rdb, mr)
			lost := &settlementLost{}
			rdb.AddHook(lost)
			u := NewUsageEmitter(rdb, nil, slog.Default(), 0)
			first, second := ObserveIngestKey(orgID, december), ObserveIngestKey(orgID, january)

			for _, at := range []time.Time{december, january} {
				m.now = func() time.Time { return at }
				held := mustReserve(t, m, orgID, size)
				lost.left.Store(2)
				emit(u, orgID, size, held)
			}
			if !mr.Exists(ingestReservationsKey(first)) || !mr.Exists(ingestReservationsKey(second)) {
				t.Fatal("fixture: both failed requests must still hold their reservation")
			}

			heal()
			emit(u, orgID, size, mustReserve(t, m, orgID, size))
			if got, err := mr.Get(first); err != nil || got != strconv.Itoa(size) {
				t.Fatalf("December counter %q (%v), want %d", got, err, size)
			}
			if mr.Exists(second) {
				t.Fatal("the event was counted in January")
			}
			if mr.Exists(ingestReservationsKey(first)) || mr.Exists(ingestReservationsKey(second)) {
				t.Fatal("a reservation is left")
			}
		})
	}
}

// The claim "1" of an older collector names no byte counter, and that collector
// counted nothing when its write failed. The try that writes the event counts
// its bytes, once, and the claim keeps its expiry and its owner.
func TestClaimWithoutACounterIsCountedByTheTryThatWritesIt(t *testing.T) {
	const orgID, size = "org-settle-unnamed", 1_000
	claimKey := testClaim().key(orgID, billingEventID("chunk"))
	for path, emit := range claimedEmits {
		t.Run(path, func(t *testing.T) {
			mr, rdb, m := reservationRig(t, orgID)
			if err := rdb.Set(context.Background(), claimKey, "1", time.Hour).Err(); err != nil {
				t.Fatal(err)
			}
			u := NewUsageEmitter(rdb, nil, slog.Default(), 0)

			heal := failedClaimedWrites["XADD refused"](t, rdb, mr)
			emit(u, orgID, size, mustReserve(t, m, orgID, size))
			wantIngest(t, rdb, orgID, 0, 0)

			heal()
			for range 2 { // the try that writes the event, and a duplicate
				emit(u, orgID, size, mustReserve(t, m, orgID, size))
				wantIngest(t, rdb, orgID, size, 0)
			}
			if got, err := mr.Get(claimKey); err != nil || got != ObserveIngestKey(orgID, time.Now()) {
				t.Fatalf("claim %q (%v), want the byte counter's key", got, err)
			}
			if ttl := mr.TTL(claimKey); ttl != time.Hour {
				t.Fatalf("the claim expires in %v, want %v as set", ttl, time.Hour)
			}

			// In the next month too it is a duplicate.
			next := time.Now().UTC().AddDate(0, 0, 40)
			m.now = func() time.Time { return next }
			emit(u, orgID, size, mustReserve(t, m, orgID, size))
			wantIngest(t, rdb, orgID, size, 0)
			if key := ObserveIngestKey(orgID, next); mr.Exists(key) || mr.Exists(ingestReservationsKey(key)) {
				t.Fatal("the duplicate was counted, or left its reservation, in the next month")
			}
		})
	}

	t.Run("not first billed", func(t *testing.T) {
		_, rdb, _ := reservationRig(t, orgID)
		if err := rdb.Set(context.Background(), claimKey, "1", time.Hour).Err(); err != nil {
			t.Fatal(err)
		}
		res := NewUsageEmitter(rdb, nil, slog.Default(), 0).EmitStorageBatch(context.Background(), []StorageUsageRecord{{
			OrgID:      orgID,
			DedupKey:   "chunk",
			AcceptedAt: time.Now(),
			Properties: StorageUsageProperties{BillingBasis: BasisRaw, RawBytes: size},
			Claim:      testClaim(),
		}})
		if res[0].Err != nil || res[0].FirstBilled {
			t.Fatalf("got %+v, want written and not first", res[0])
		}
		wantIngest(t, rdb, orgID, size, 0)
	})
}

// A duplicate that comes in the next month is not counted there either, and its
// reservation in that month ends.
func TestDuplicateInTheNextMonthIsNotCounted(t *testing.T) {
	const orgID, size = "org-settle-month", 4096
	december := time.Date(2026, 12, 31, 23, 59, 59, 0, time.UTC)
	january := time.Date(2027, 1, 1, 0, 0, 1, 0, time.UTC)
	mr, rdb, m := reservationRig(t, orgID)
	u := NewUsageEmitter(rdb, nil, slog.Default(), 0)
	for _, at := range []time.Time{december, january} {
		m.now = func() time.Time { return at }
		u.now = m.now
		owner := UsageOwner{OrgID: orgID, Reservation: mustReserve(t, m, orgID, size)}
		u.EmitIngestionClaimedFor(owner, 1, 2, size, "chunk", testClaim())
	}

	first, second := ObserveIngestKey(orgID, december), ObserveIngestKey(orgID, january)
	if got, err := mr.Get(first); err != nil || got != strconv.Itoa(size) {
		t.Fatalf("December counter %q (%v), want %d", got, err, size)
	}
	if mr.Exists(second) {
		t.Fatal("the duplicate was counted in January")
	}
	if mr.Exists(ingestReservationsKey(first)) || mr.Exists(ingestReservationsKey(second)) {
		t.Fatal("a reservation is left")
	}
}
