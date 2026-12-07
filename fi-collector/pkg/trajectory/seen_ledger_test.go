package trajectory

import (
	"context"
	"errors"
	"reflect"
	"strconv"
	"strings"
	"testing"
	"time"
)

// TTL of a key without expiry, as go-redis reports it.
const ledgerNoTTL = time.Duration(-1)

func TestParseLedger(t *testing.T) {
	const day = 10
	now := int64(day*86400 + 3600)
	big := strconv.FormatInt(maxReservation, 10)
	cases := []struct {
		name       string
		raw, wit   string
		ttl, witTT time.Duration
		days       map[int64]int64
		live       int64
	}{
		{name: "bootstrap", raw: "1;", wit: "0", days: map[int64]int64{}},
		{name: "live buckets", raw: "1;11:100;12:50", wit: "150", days: map[int64]int64{11: 100, 12: 50}, live: 150},
		{name: "expired bucket dropped", raw: "1;10:100;12:50", wit: "150", days: map[int64]int64{12: 50}, live: 50},
		{name: "past bucket dropped", raw: "1;3:7", wit: "7", days: map[int64]int64{}},
		{name: "six buckets", raw: "1;11:1;12:1;13:1;14:1;15:1;16:1", wit: "6", days: map[int64]int64{11: 1, 12: 1, 13: 1, 14: 1, 15: 1, 16: 1}, live: 6},
		{name: "total at the clamp", raw: "1;11:" + big, wit: big, days: map[int64]int64{11: maxReservation}, live: maxReservation},

		{name: "seven buckets", raw: "1;11:1;12:1;13:1;14:1;15:1;16:1;17:1", wit: "7"},
		{name: "ledger with TTL", raw: "1;11:1", wit: "1", ttl: time.Hour},
		{name: "witness with TTL", raw: "1;11:1", wit: "1", witTT: time.Hour},
		{name: "bootstrap with TTL", raw: "1;", wit: "0", ttl: time.Hour},
		{name: "ledger missing", raw: "", wit: "0", ttl: -2 * time.Nanosecond},
		{name: "ledger empty", raw: "", wit: "0"},
		{name: "witness missing", raw: "1;", wit: "", witTT: -2 * time.Nanosecond},
		{name: "empty ledger, nonzero witness", raw: "1;", wit: "5"},
		{name: "other version", raw: "2;11:1", wit: "1"},
		{name: "longer than 256", raw: "1;11:1;" + strings.Repeat("9", 256), wit: "1"},
		{name: "duplicate day", raw: "1;11:1;11:2", wit: "3"},
		{name: "zero count", raw: "1;11:0", wit: "0"},
		{name: "negative count", raw: "1;11:-1", wit: "-1"},
		{name: "day zero", raw: "1;0:5", wit: "5"},
		{name: "bucket without colon", raw: "1;115", wit: "5"},
		{name: "non-numeric day", raw: "1;x:5", wit: "5"},
		{name: "witness mismatch", raw: "1;11:5", wit: "6"},
		{name: "witness non-numeric", raw: "1;11:5", wit: "five"},
		{name: "total above the clamp", raw: "1;11:" + big + ";12:1", wit: big},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			ttl, witTT := tc.ttl, tc.witTT
			if ttl == 0 {
				ttl = ledgerNoTTL
			}
			if witTT == 0 {
				witTT = ledgerNoTTL
			}
			days, live, err := parseLedger(tc.raw, tc.wit, ttl, witTT, now)
			if tc.days == nil {
				if !errors.Is(err, errLedger) || days != nil || live != 0 {
					t.Fatalf("got %v %d %v, want errLedger", days, live, err)
				}
				return
			}
			if err != nil || live != tc.live || !reflect.DeepEqual(days, tc.days) {
				t.Fatalf("got %v %d %v, want %v %d", days, live, err, tc.days, tc.live)
			}
		})
	}
}

func TestEncodeLedgerRoundTrip(t *testing.T) {
	days := map[int64]int64{20: 3, 11: 704, 15: 1}
	raw := encodeLedger(days)
	if raw != "1;11:704;15:1;20:3" {
		t.Fatalf("encodeLedger = %q", raw)
	}
	got, live, err := parseLedger(raw, "708", ledgerNoTTL, ledgerNoTTL, 10*86400)
	if err != nil || live != 708 || !reflect.DeepEqual(got, days) {
		t.Fatalf("round trip: %v %d %v", got, live, err)
	}
	if encodeLedger(map[int64]int64{}) != "1;" {
		t.Fatal("empty ledger must encode as the bootstrap value")
	}
}

func seenLedgerWitness(t *testing.T, env *seenV2Env) string {
	t.Helper()
	v, err := env.mr.Get(seenBudgetWitness)
	if err != nil {
		t.Fatal(err)
	}
	return v
}

// reserve admits a field whose key expires at most 97 hours after Redis TIME
// (two 48h reuse ages plus the 1h slack). A key expiring one second later is
// refused, without a Redis error and without a reservation.
func TestBudgetRefusesExpiryBeyond97h(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	s := env.store(SeenOptions{RedisMaxBytes: 1 << 20, RedisMaxFraction: -1})
	x := Item{ProjectID: seenV2Pid, ScopeID: seenV2Sess, ItemHash: seenV2HashA}
	// A commit stamped 48h ahead lands in the generation starting then; its
	// key expires 4 generations (48h) plus 1h later: seenV2T0 + 97h.
	at := seenV2T0.Add(48 * time.Hour)
	g := seenGen(at, seenV2Rlen)
	if exp := seenExpireAt(g, seenV2Rlen); !exp.Equal(seenV2T0.Add(97 * time.Hour)) {
		t.Fatalf("fixture: expiry %s", exp)
	}
	s.Check(ctx, []Item{x}, seenV2TokA) // create the epoch and the empty ledger
	key := seenKey(seenV2Pid, env.epoch(), seenV2Sess, g, seenV2Rlen)

	// Redis TIME one second before seenV2T0: the expiry is 97h + 1s ahead.
	env.mr.SetTime(seenV2T0.Add(-time.Second))
	s.Commit(ctx, []Item{x}, SeenStamp{Committer: seenV2TokA, At: at})
	if env.mr.Exists(key) {
		t.Fatal("field expiring more than 97h ahead was written")
	}
	if w := seenLedgerWitness(t, env); w != "0" {
		t.Fatalf("refused field was reserved: witness %s", w)
	}
	if st := s.Stats(); st.BudgetSkips != 1 || st.RedisErrors != 0 {
		t.Fatalf("97h refusal: %+v", st)
	}

	// Redis TIME at seenV2T0: the expiry is exactly 97h ahead and admitted.
	env.mr.SetTime(seenV2T0)
	s.Commit(ctx, []Item{x}, SeenStamp{Committer: seenV2TokA, At: at})
	if v := env.mr.HGet(key, x.ItemHash); v != seenV2TokA {
		t.Fatalf("field expiring exactly 97h ahead not admitted: %q", v)
	}
	if st := s.Stats(); st.BudgetSkips != 1 || st.RedisErrors != 0 {
		t.Fatalf("97h admission: %+v", st)
	}
}

// The ledger holds at most six expiry days. With six other days live, a field
// whose expiry day is not among them is refused; when its day is one of the
// six it is admitted into that bucket.
func TestBudgetRefusesSeventhExpiryDay(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	s := env.store(SeenOptions{RedisMaxBytes: 1 << 20, RedisMaxFraction: -1})
	x := Item{ProjectID: seenV2Pid, ScopeID: seenV2Sess, ItemHash: seenV2HashA}
	s.Check(ctx, []Item{x}, seenV2TokA) // create the epoch and the empty ledger
	g := seenGen(seenV2T0, seenV2Rlen)
	key := seenKey(seenV2Pid, env.epoch(), seenV2Sess, g, seenV2Rlen)
	dx := (seenExpireAt(g, seenV2Rlen).Unix() + 86399) / 86400
	seed := func(days map[int64]int64) string {
		var total int64
		for _, n := range days {
			total += n
		}
		raw := encodeLedger(days)
		if err := env.mr.Set(seenBudgetKey, raw); err != nil {
			t.Fatal(err)
		}
		if err := env.mr.Set(seenBudgetWitness, strconv.FormatInt(total, 10)); err != nil {
			t.Fatal(err)
		}
		return raw
	}

	other := map[int64]int64{}
	for i := int64(0); i < 6; i++ {
		other[dx+10+i] = 1
	}
	raw := seed(other)
	s.Commit(ctx, []Item{x}, SeenStamp{Committer: seenV2TokA})
	if env.mr.Exists(key) {
		t.Fatal("field in a seventh expiry day was written")
	}
	if got, _ := env.mr.Get(seenBudgetKey); got != raw || seenLedgerWitness(t, env) != "6" {
		t.Fatalf("refused field changed the ledger: %q witness %s", got, seenLedgerWitness(t, env))
	}
	if st := s.Stats(); st.BudgetSkips != 1 || st.RedisErrors != 0 {
		t.Fatalf("seventh-day refusal: %+v", st)
	}

	// Control: the same six-bucket ledger shape, but one bucket is x's day.
	own := map[int64]int64{dx: 1}
	for i := int64(0); i < 5; i++ {
		own[dx+10+i] = 1
	}
	seed(own)
	s.Commit(ctx, []Item{x}, SeenStamp{Committer: seenV2TokA})
	if v := env.mr.HGet(key, x.ItemHash); v != seenV2TokA {
		t.Fatalf("field in an existing expiry day not admitted: %q", v)
	}
	if w := seenLedgerWitness(t, env); w == "6" {
		t.Fatal("admitted field was not reserved")
	}
	if st := s.Stats(); st.BudgetSkips != 1 || st.RedisErrors != 0 {
		t.Fatalf("existing-day admission: %+v", st)
	}
}
