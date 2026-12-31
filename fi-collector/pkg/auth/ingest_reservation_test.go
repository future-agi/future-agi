package auth

import (
	"context"
	"errors"
	"log/slog"
	"slices"
	"strconv"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

func reservationRig(t *testing.T, orgID string) (*miniredis.Miniredis, *redis.Client, *Metering) {
	t.Helper()
	mr, rdb, m := newEdgeMetering(t, orgID, "free")
	setTracingMode(t, rdb, orgID, "storage")
	return mr, rdb, m
}

func reservedCount(t *testing.T, rdb *redis.Client, orgID string) int64 {
	t.Helper()
	n, err := rdb.ZCard(context.Background(), ingestReservationsKey(ObserveIngestKey(orgID, time.Now()))).Result()
	if err != nil {
		t.Fatal(err)
	}
	return n
}

func countedBytes(t *testing.T, rdb *redis.Client, orgID string) int64 {
	t.Helper()
	n, err := rdb.Get(context.Background(), ObserveIngestKey(orgID, time.Now())).Int64()
	if err != nil && err != redis.Nil {
		t.Fatal(err)
	}
	return n
}

func mustReserve(t *testing.T, m *Metering, orgID string, amount int64) *IngestReservation {
	t.Helper()
	check, held := m.ReserveIngestBytes(context.Background(), orgID, amount)
	if !check.Allowed || check.Unchecked || held == nil {
		t.Fatalf("reserving %d bytes: %+v (reservation %v), want admitted and reserved", amount, check, held)
	}
	return held
}

func mustRefuse(t *testing.T, m *Metering, orgID string, amount int64) {
	t.Helper()
	check, held := m.ReserveIngestBytes(context.Background(), orgID, amount)
	if check.Allowed || check.ErrorCode != "FREE_TIER_LIMIT" || held != nil {
		t.Fatalf("reserving %d bytes: %+v (reservation %v), want refused and nothing reserved", amount, check, held)
	}
}

// Requests admitted at the same time, none of them counted yet, never pass the
// allowance together.
func TestConcurrentIngestReservationsStayWithinAllowance(t *testing.T) {
	const orgID, size = "org-reserve-concurrent", 100_000_000
	_, rdb, m := reservationRig(t, orgID)

	const requests = 24
	checks := make([]CheckResult, requests)
	var wg sync.WaitGroup
	for i := range checks {
		wg.Add(1)
		go func() {
			defer wg.Done()
			checks[i], _ = m.ReserveIngestBytes(context.Background(), orgID, size)
		}()
	}
	wg.Wait()

	admitted := 0
	for i, check := range checks {
		switch {
		case check.Unchecked:
			t.Fatalf("request %d was admitted unchecked: %+v", i, check)
		case check.Allowed:
			admitted++
		case check.ErrorCode != "FREE_TIER_LIMIT":
			t.Fatalf("request %d refused with %+v", i, check)
		}
	}
	if admitted != 10 {
		t.Fatalf("%d requests of 100 MB admitted against 1 GB, want 10", admitted)
	}
	if n := reservedCount(t, rdb, orgID); n != 10 {
		t.Fatalf("%d reservations, want 10", n)
	}
	if n := countedBytes(t, rdb, orgID); n != 0 {
		t.Fatalf("admission moved the byte counter to %d", n)
	}
}

// Counting a request's bytes ends its reservation: they are held against the
// allowance once, before and after.
func TestIngestReservationSettledWithItsUsage(t *testing.T) {
	for _, buffered := range []bool{false, true} {
		t.Run("buffered="+strconv.FormatBool(buffered), func(t *testing.T) {
			const orgID = "org-reserve-settle"
			_, rdb, m := reservationRig(t, orgID)
			u := NewUsageEmitter(rdb, nil, slog.Default(), 0)
			if buffered {
				u = NewBufferedUsageEmitter(rdb, nil, slog.Default(), 0)
			}
			held := mustReserve(t, m, orgID, 600_000_000)
			mustRefuse(t, m, orgID, 400_000_001)

			u.EmitIngestionFor(UsageOwner{OrgID: orgID, Reservation: held}, 1, 1, 600_000_000, "settle")
			u.Close()

			if n := countedBytes(t, rdb, orgID); n != 600_000_000 {
				t.Fatalf("counted %d bytes, want 600000000", n)
			}
			if n := reservedCount(t, rdb, orgID); n != 0 {
				t.Fatalf("%d reservations left after the bytes were counted", n)
			}
			if ttl := rdb.TTL(context.Background(), ObserveIngestKey(orgID, time.Now())).Val(); ttl <= 0 {
				t.Fatalf("byte counter has no expiry (%v)", ttl)
			}
			mustRefuse(t, m, orgID, 400_000_001)
			mustReserve(t, m, orgID, 400_000_000)
		})
	}
}

// A released reservation gives its bytes back, once, and one that nothing
// settles expires.
func TestIngestReservationReleasedAndExpired(t *testing.T) {
	const orgID = "org-reserve-release"
	mr, rdb, m := reservationRig(t, orgID)

	held := mustReserve(t, m, orgID, 1_000_000_000)
	mustRefuse(t, m, orgID, 1)
	held.Release()
	second := mustReserve(t, m, orgID, 1_000_000_000)
	held.Release()
	mustRefuse(t, m, orgID, 1)

	// The collector that made the second one stopped: its time has passed,
	// while other requests keep the set itself alive.
	key := ingestReservationsKey(ObserveIngestKey(orgID, time.Now()))
	if ttl := mr.TTL(key); ttl <= 0 || ttl > ingestReservationTTL {
		t.Fatalf("reservations expire in %v, want at most %v", ttl, ingestReservationTTL)
	}
	past := float64(time.Now().Add(-time.Second).UnixMilli())
	if err := rdb.ZAdd(context.Background(), key, redis.Z{Score: past, Member: second.member}).Err(); err != nil {
		t.Fatal(err)
	}
	mustReserve(t, m, orgID, 1_000_000_000)
	if n := reservedCount(t, rdb, orgID); n != 1 {
		t.Fatalf("%d reservations, want only the new one", n)
	}

	(*IngestReservation)(nil).Release()
}

// The script sent again after a lost reply does not count the request against
// itself.
func TestIngestReservationSentAgain(t *testing.T) {
	const orgID = "org-reserve-again"
	_, rdb, _ := reservationRig(t, orgID)
	counterKey := ObserveIngestKey(orgID, time.Now())
	r := newIngestReservation(rdb, counterKey, 700)
	for i := range 2 {
		if got, err := r.reserve(context.Background(), time.Now(), 1000, 700); err != nil || got != 0 {
			t.Fatalf("attempt %d: %d, %v; want 0, nil", i, got, err)
		}
	}
	if n := reservedCount(t, rdb, orgID); n != 1 {
		t.Fatalf("%d reservations, want 1", n)
	}
}

// redisAnswer is an error that Redis itself answered.
type redisAnswer string

func (e redisAnswer) Error() string { return string(e) }
func (redisAnswer) RedisError()     {}

// refusedAmount answers as a Redis does that refuses the events of one amount
// and executes the rest of their batch.
type refusedAmount struct {
	beforeUsageWrites
	amount string
	off    atomic.Bool
}

func (h *refusedAmount) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		var refused, rest []redis.Cmder
		for _, cmd := range cmds {
			if cmd.Name() == "xadd" && !h.off.Load() && slices.Contains(cmd.Args(), any(h.amount)) {
				refused = append(refused, cmd)
			} else {
				rest = append(rest, cmd)
			}
		}
		if len(refused) == 0 {
			return next(ctx, cmds)
		}
		if len(rest) > 0 {
			if err := next(ctx, rest); err != nil {
				return err
			}
		}
		err := redisAnswer("OOM command not allowed when used memory > 'maxmemory'.")
		for _, cmd := range refused {
			cmd.SetErr(err)
		}
		return err
	}
}

// An event that Redis refuses while it takes the rest of the batch is not
// counted, and its bytes stay reserved. They are counted if a later try writes
// it.
func TestRefusedEventInMixedBatchIsNotCounted(t *testing.T) {
	for _, takenLater := range []bool{false, true} {
		t.Run("taken later="+strconv.FormatBool(takenLater), func(t *testing.T) {
			_, rdb, m := reservationRig(t, goldenOrg)
			u := NewBufferedUsageEmitter(rdb, nil, slog.Default(), 0)
			started, release := make(chan struct{}), make(chan struct{})
			u.submit(func() map[string]any { close(started); <-release; return nil })
			<-started
			redisRefuses := &refusedAmount{amount: "1000"}
			rdb.AddHook(redisRefuses)
			owner := func(amount int64) UsageOwner {
				return UsageOwner{OrgID: goldenOrg, Reservation: mustReserve(t, m, goldenOrg, amount)}
			}

			// The worker is inside its first entry, so all three join one batch.
			refused := owner(1_000)
			u.EmitIngestionFor(refused, 1, 1, 1_000, "refused")
			u.EmitIngestionFor(owner(2_000), 1, 1, 2_000, "second")
			u.EmitIngestionFor(owner(4_000), 1, 1, 4_000, "third")
			close(release)
			waitFor(t, func() bool { return u.UsageSnapshot().Kept == 1 })

			if n := countedBytes(t, rdb, goldenOrg); n != 6_000 {
				t.Fatalf("counted %d bytes, want 6000 from the two written events", n)
			}
			members, err := rdb.ZRange(context.Background(), ingestReservationsKey(ObserveIngestKey(goldenOrg, time.Now())), 0, -1).Result()
			if err != nil || !slices.Equal(members, []string{refused.Reservation.member}) {
				t.Fatalf("reservations %v (%v), want only the refused event's", members, err)
			}

			redisRefuses.off.Store(takenLater)
			u.Close() // tries it once more
			wantCounted, wantReserved := int64(6_000), int64(1)
			if takenLater {
				wantCounted, wantReserved = 7_000, 0
			}
			if n := countedBytes(t, rdb, goldenOrg); n != wantCounted {
				t.Fatalf("counted %d bytes at the end, want %d", n, wantCounted)
			}
			if n := reservedCount(t, rdb, goldenOrg); n != wantReserved {
				t.Fatalf("%d reservations at the end, want %d", n, wantReserved)
			}
		})
	}
}

// settlementLost breaks the connection on the next settlements, before Redis
// got them or after it executed them. The client sees the same error for both.
type settlementLost struct {
	beforeUsageWrites
	executed bool
	left     atomic.Int32
}

func (h *settlementLost) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		event := slices.ContainsFunc(cmds, func(cmd redis.Cmder) bool { return cmd.Name() == "xadd" })
		if event || h.left.Add(-1) < 0 {
			return next(ctx, cmds)
		}
		if h.executed {
			_ = next(ctx, cmds)
		}
		err := errors.New("connection reset by peer")
		for _, cmd := range cmds {
			cmd.SetErr(err)
		}
		return err
	}
}

// A settlement whose outcome is unknown is sent again and counts its bytes
// once, whether Redis had executed it or not.
func TestSettlementWithUnknownOutcomeCountsOnce(t *testing.T) {
	const orgID, size = "org-reserve-unknown", 5_000
	for name, c := range map[string]struct {
		executed, reserved bool
		lost               int32
	}{
		"executed":                      {executed: true, reserved: true, lost: 1},
		"executed, both answers lost":   {executed: true, reserved: true, lost: 2},
		"executed, without reservation": {executed: true, lost: 1},
		"not executed":                  {reserved: true, lost: 1},
	} {
		t.Run(name, func(t *testing.T) {
			_, rdb, m := reservationRig(t, orgID)
			u := NewUsageEmitter(rdb, nil, slog.Default(), 0)
			owner := UsageOwner{OrgID: orgID}
			if c.reserved {
				owner.Reservation = mustReserve(t, m, orgID, size)
			}
			lost := &settlementLost{executed: c.executed}
			lost.left.Store(c.lost)
			rdb.AddHook(lost)

			u.EmitIngestionFor(owner, 1, 1, size, "unknown")

			if left := lost.left.Load(); left > 0 {
				t.Fatalf("fixture: %d settlements were still to be lost", left)
			}
			if n := countedBytes(t, rdb, orgID); n != size {
				t.Fatalf("counted %d bytes, want %d once", n, size)
			}
			if n := reservedCount(t, rdb, orgID); n != 0 {
				t.Fatalf("%d reservations left", n)
			}
		})
	}
}

// Usage that comes after its reservation is gone still counts.
func TestUsageCountsWithoutItsExpiredReservation(t *testing.T) {
	const orgID = "org-reserve-late"
	_, rdb, m := reservationRig(t, orgID)
	held := mustReserve(t, m, orgID, 4096)
	held.Release()
	NewUsageEmitter(rdb, nil, slog.Default(), 0).EmitIngestionFor(UsageOwner{OrgID: orgID, Reservation: held}, 1, 1, 4096, "late")
	if n := countedBytes(t, rdb, orgID); n != 4096 {
		t.Fatalf("counted %d bytes, want 4096", n)
	}
}

// A request admitted in the last second of a month is counted in that month,
// where its bytes were reserved, also when its usage comes in the next one.
func TestIngestReservationSettledInTheMonthOfAdmission(t *testing.T) {
	const orgID, size = "org-reserve-month", 4096
	const december, january = "obsbytes:org-reserve-month:2026-12", "obsbytes:org-reserve-month:2027-01"
	admittedAt := time.Date(2026, 12, 31, 23, 59, 59, 0, time.UTC)
	settledAt := time.Date(2027, 1, 1, 0, 0, 1, 0, time.UTC)
	mr, rdb, m := reservationRig(t, orgID)
	m.now = func() time.Time { return admittedAt }
	u := NewUsageEmitter(rdb, nil, slog.Default(), 0)
	u.now = func() time.Time { return settledAt }

	held := mustReserve(t, m, orgID, size)
	if !mr.Exists(ingestReservationsKey(december)) {
		t.Fatal("the bytes are not reserved in the month of admission")
	}
	u.EmitIngestionFor(UsageOwner{OrgID: orgID, Reservation: held}, 1, 1, size, "month")

	if got, err := mr.Get(december); err != nil || got != strconv.Itoa(size) {
		t.Fatalf("December counter %q (%v), want %d", got, err, size)
	}
	if mr.Exists(ingestReservationsKey(december)) {
		t.Fatal("the reservation is left after the bytes were counted")
	}
	if mr.Exists(january) || mr.Exists(ingestReservationsKey(january)) {
		t.Fatal("the bytes were counted or reserved in January")
	}
}

// Nothing is reserved where the collector's byte counter does not cap the org,
// and a pause refuses without leaving a reservation.
func TestIngestReservationOnlyAgainstOwnCounter(t *testing.T) {
	const orgID = "org-reserve-none"
	ctx := context.Background()

	t.Run("paid plan", func(t *testing.T) {
		mr, rdb, m := reservationRig(t, orgID)
		_ = mr.Set("plan:"+orgID, "team")
		if check, held := m.ReserveIngestBytes(ctx, orgID, 5_000_000_000); !check.Allowed || held != nil {
			t.Fatalf("got %+v, reservation %v", check, held)
		}
		if n := reservedCount(t, rdb, orgID); n != 0 {
			t.Fatalf("%d reservations", n)
		}
	})
	t.Run("lifetime counter", func(t *testing.T) {
		mr, rdb, m := reservationRig(t, orgID)
		_ = mr.Set("existing_org:"+orgID, "0")
		_ = mr.Set(LifetimeUsageKey(orgID, "observe_ingest_gb"), "100")
		if check, held := m.ReserveIngestBytes(ctx, orgID, 100); !check.Allowed || held != nil {
			t.Fatalf("got %+v, reservation %v", check, held)
		}
		if n := reservedCount(t, rdb, orgID); n != 0 {
			t.Fatalf("%d reservations", n)
		}
	})
	t.Run("paused", func(t *testing.T) {
		mr, rdb, m := reservationRig(t, orgID)
		_ = mr.Set("pause:"+orgID+":total_spend", "1")
		if check, held := m.ReserveIngestBytes(ctx, orgID, 100); check.Allowed || check.ErrorCode != "BUDGET_PAUSED" || held != nil {
			t.Fatalf("got %+v, reservation %v", check, held)
		}
		if n := reservedCount(t, rdb, orgID); n != 0 {
			t.Fatalf("%d reservations", n)
		}
	})
	t.Run("no metering", func(t *testing.T) {
		var m *Metering
		if check, held := m.ReserveIngestBytes(ctx, orgID, 100); !check.Allowed || held != nil {
			t.Fatalf("got %+v, reservation %v", check, held)
		}
	})
}
