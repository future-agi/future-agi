package pricing

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgtype"
	"github.com/redis/go-redis/v9"
)

type fakeRow struct {
	in, out float64
	err     error

	// The dated prices of the row, oldest first.
	froms     []time.Time
	ins, outs []float64
}

func (r fakeRow) Scan(dest ...any) error {
	if r.err != nil {
		return r.err
	}
	*(dest[0].(*float64)) = r.in
	*(dest[1].(*float64)) = r.out
	if len(dest) >= 5 {
		*(dest[2].(*[]time.Time)) = r.froms
		*(dest[3].(*[]float64)) = r.ins
		*(dest[4].(*[]float64)) = r.outs
	}
	return nil
}

type fakeDB struct {
	row     fakeRow
	calls   int
	onQuery func()

	// refuse, when set, answers a statement that names this table with
	// PostgreSQL's undefined_table error.
	refuse string

	// rows, when set, answers only these exact (organization, model,
	// workspace) query arguments; any other lookup finds no row.
	rows map[[3]string]fakeRow
}

// QueryRow records that a call happened and propagates the RECEIVED ctx's
// cancellation state: if the ctx handed to QueryRow is already done, it
// returns a row that errors with ctx.Err() — mimicking how pgx would behave
// against a cancelled context. This lets tests prove Cost detaches the
// query context from the caller's ctx (see TestCustomPricing_DetachesFromCallerCtx).
func (f *fakeDB) QueryRow(ctx context.Context, sql string, args ...any) pgx.Row {
	f.calls++
	if f.onQuery != nil {
		f.onQuery()
	}
	if err := ctx.Err(); err != nil {
		return fakeRow{err: err}
	}
	if f.refuse != "" && strings.Contains(sql, f.refuse) {
		return fakeRow{err: &pgconn.PgError{Code: "42P01", Message: "relation does not exist"}}
	}
	if f.rows != nil {
		var key [3]string
		for i := range key {
			if i < len(args) {
				key[i], _ = args[i].(string)
			}
		}
		if row, ok := f.rows[key]; ok {
			return row
		}
		return fakeRow{err: pgx.ErrNoRows}
	}
	return f.row
}

func TestCustomPricing_PerMillionTokens(t *testing.T) {
	db := &fakeDB{row: fakeRow{in: 2.50, out: 10}}
	cp := NewCustomPricing(db, time.Hour, slog.Default())
	for _, tc := range []struct {
		name          string
		input, output int32
		want          float64
	}{
		{"million input", 1_000_000, 0, 2.50},
		{"mixed input and output", 200_000, 50_000, 1.00},
		{"small output", 0, 1_000, 0.01},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, ok := cp.Cost(context.Background(), "org-1", "ws-1", "acme-model", tc.input, tc.output, true, time.Now())
			if !ok || got < tc.want-1e-9 || got > tc.want+1e-9 {
				t.Fatalf("want %v USD, got %v (found=%v)", tc.want, got, ok)
			}
		})
	}
	// The same cached settings retain their legacy interpretation outside Observe.
	if got, ok := cp.Cost(context.Background(), "org-1", "ws-1", "acme-model", 1_000_000, 0, false, time.Now()); !ok || got != 2500 {
		t.Fatalf("non-Observe control: want 2500 USD, got %v (found=%v)", got, ok)
	}
}

func TestCustomPricing_CachesPositiveAndNegative(t *testing.T) {
	db := &fakeDB{row: fakeRow{in: 1, out: 1}}
	cp := NewCustomPricing(db, time.Hour, slog.Default())
	cp.Cost(context.Background(), "org-1", "ws-1", "m", 10, 10, true, time.Now())
	cp.Cost(context.Background(), "org-1", "ws-1", "m", 10, 10, true, time.Now())
	if db.calls != 1 {
		t.Fatalf("positive result must be cached, got %d queries", db.calls)
	}

	// Not-found is cached too (Django cached {"not_found": True} for 24h).
	db2 := &fakeDB{row: fakeRow{err: pgx.ErrNoRows}}
	cp2 := NewCustomPricing(db2, time.Hour, slog.Default())
	if _, ok := cp2.Cost(context.Background(), "org-2", "ws-2", "ghost", 10, 10, true, time.Now()); ok {
		t.Fatal("missing custom model must return ok=false")
	}
	cp2.Cost(context.Background(), "org-2", "ws-2", "ghost", 10, 10, true, time.Now())
	if db2.calls != 1 {
		t.Fatalf("negative result must be cached, got %d queries", db2.calls)
	}
}

func TestCustomPricing_DBErrorCachedBriefly(t *testing.T) {
	db := &fakeDB{row: fakeRow{err: errors.New("conn refused")}}
	cp := NewCustomPricing(db, time.Hour, slog.Default())
	if _, ok := cp.Cost(context.Background(), "org-3", "ws-3", "m", 10, 10, true, time.Now()); ok {
		t.Fatal("db error must yield ok=false")
	}
	// Second immediate call must be served from the short error-TTL cache
	// entry, not re-query the DB.
	if _, ok := cp.Cost(context.Background(), "org-3", "ws-3", "m", 10, 10, true, time.Now()); ok {
		t.Fatal("db error must yield ok=false")
	}
	if db.calls != 1 {
		t.Fatalf("transient error must be cached for errTTL, got %d queries", db.calls)
	}

	// Age the cached error entry past errTTL (in-package access to cp.cache)
	// and confirm the next call re-queries rather than serving the stale
	// error entry forever.
	key := cp.cacheKey("org-3", "ws-3", "m")
	cp.mu.Lock()
	e, cached := cp.cache[key]
	e.expires = time.Now().Add(-time.Second)
	cp.cache[key] = e
	cp.mu.Unlock()
	if !cached {
		t.Fatal("error entry not cached under its key")
	}

	if _, ok := cp.Cost(context.Background(), "org-3", "ws-3", "m", 10, 10, true, time.Now()); ok {
		t.Fatal("db error must yield ok=false")
	}
	if db.calls != 2 {
		t.Fatalf("expired error entry must trigger a re-query, got %d queries", db.calls)
	}
}

// TestCustomPricing_DBErrorLogLeavesOutTheModel proves the failed-lookup
// warning names the organization and workspace but not the span's model text.
func TestCustomPricing_DBErrorLogLeavesOutTheModel(t *testing.T) {
	var buf bytes.Buffer
	logger := slog.New(slog.NewTextHandler(&buf, nil))
	db := &fakeDB{row: fakeRow{err: errors.New("conn refused")}}
	cp := NewCustomPricing(db, time.Hour, logger)
	const model = "model-text-7f3c-not-for-logs"
	if _, ok := cp.Cost(context.Background(), "org-log", "ws-log", model, 10, 10, true, time.Now()); ok {
		t.Fatal("db error must yield ok=false")
	}
	out := buf.String()
	if !strings.Contains(out, "custom pricing lookup failed") {
		t.Fatalf("expected the lookup warning, got %q", out)
	}
	for _, want := range []string{"org=org-log", "workspace=ws-log", "conn refused"} {
		if !strings.Contains(out, want) {
			t.Fatalf("warning must carry %q, got %q", want, out)
		}
	}
	if strings.Contains(out, model) {
		t.Fatalf("warning must not carry the model text, got %q", out)
	}
}

// TestCustomPricing_DetachesFromCallerCtx proves Cost's PG query runs on a
// context detached from the caller's (request) ctx: under the old code,
// QueryRow received the caller's ctx directly, so an already-cancelled
// caller ctx would have made pgx fail the query immediately (and poison the
// negative cache for errTTL). With detachment, the query context is fresh
// (bounded only by pgQueryTimeout), so a success-configured fakeDB still
// succeeds even though the caller handed in a cancelled ctx.
func TestCustomPricing_DetachesFromCallerCtx(t *testing.T) {
	db := &fakeDB{row: fakeRow{in: 1, out: 2}}
	cp := NewCustomPricing(db, time.Hour, slog.Default())

	cancelledCtx, cancel := context.WithCancel(context.Background())
	cancel() // already cancelled before Cost is even called

	c, ok := cp.Cost(cancelledCtx, "org-detach", "ws-detach", "m", 10, 10, true, time.Now())
	if !ok {
		t.Fatal("want ok=true: the detached query context must not inherit the caller's cancellation")
	}
	want := 0.000030 // 10 tokens at each of $1 and $2 per million
	if c < want-1e-9 || c > want+1e-9 {
		t.Fatalf("want %v, got %v", want, c)
	}
	if db.calls != 1 {
		t.Fatalf("want 1 query, got %d", db.calls)
	}
}

// TestCustomPricing_SweepsExpiredEntriesOnGrowth proves the write path
// sweeps expired cache entries once the cache reaches cacheSweepThreshold,
// so a long-running process doesn't accumulate dead (org,model) entries
// forever.
func TestCustomPricing_SweepsExpiredEntriesOnGrowth(t *testing.T) {
	db := &fakeDB{row: fakeRow{in: 1, out: 1}}
	cp := NewCustomPricing(db, time.Hour, slog.Default())

	// Seed the cache with more than cacheSweepThreshold entries, all
	// already expired.
	cp.mu.Lock()
	for i := 0; i < cacheSweepThreshold+10; i++ {
		key := "org-sweep" + "\x00" + "model-" + string(rune(i))
		cp.cache[key] = customEntry{
			found:   true,
			expires: time.Now().Add(-time.Hour), // expired
		}
	}
	seeded := len(cp.cache)
	cp.mu.Unlock()

	if seeded < cacheSweepThreshold {
		t.Fatalf("test setup: seeded %d entries, want >= %d", seeded, cacheSweepThreshold)
	}

	// One Cost call for a brand-new key forces the write path (cache miss),
	// which — because len(cache) >= cacheSweepThreshold — sweeps expired
	// entries before inserting the new one.
	if _, ok := cp.Cost(context.Background(), "org-new", "ws-new", "m", 10, 10, true, time.Now()); !ok {
		t.Fatal("want ok=true")
	}

	cp.mu.RLock()
	after := len(cp.cache)
	cp.mu.RUnlock()

	// All the seeded entries were expired, so only the one freshly-inserted
	// entry should remain.
	if after != 1 {
		t.Fatalf("want expired entries swept (cache size 1 after sweep+insert), got %d", after)
	}
}

// A price visible from one workspace never prices a sibling workspace's span,
// whichever workspace asks first, on a cold or a warm cache.
func TestCustomPricing_ScopedToWorkspace(t *testing.T) {
	for _, order := range [][]string{{"ws-a", "ws-b"}, {"ws-b", "ws-a"}} {
		db := &fakeDB{rows: map[[3]string]fakeRow{{"org", "m", "ws-a"}: {in: 100}}}
		cp := NewCustomPricing(db, time.Hour, slog.Default())
		want := map[string]float64{"ws-a": 0.10}
		for _, pass := range []string{"cold", "warm"} {
			for _, ws := range order {
				got, ok := cp.Cost(context.Background(), "org", ws, "m", 1000, 0, true, time.Now())
				if w, priced := want[ws]; ok != priced || got != w {
					t.Fatalf("%v %s %s: got %v ok=%v, want %v priced=%v", order, pass, ws, got, ok, w, priced)
				}
			}
		}
		if db.calls != 2 {
			t.Fatalf("%v: want one lookup per workspace, got %d", order, db.calls)
		}
	}

	// No workspace scope: nothing is read and nothing is priced.
	db := &fakeDB{row: fakeRow{in: 100}}
	cp := NewCustomPricing(db, time.Hour, slog.Default())
	if got, ok := cp.Cost(context.Background(), "org", "", "m", 1000, 0, true, time.Now()); ok || db.calls != 0 {
		t.Fatalf("workspace-less lookup: got %v ok=%v after %d queries", got, ok, db.calls)
	}
}

func TestCustomPricing_InvalidateOrgEvictsPositiveAndNegative(t *testing.T) {
	db := &fakeDB{rows: map[[3]string]fakeRow{
		{"org-1", "m", "ws-1"}:     {in: 1, out: 1},
		{"org-2", "other", "ws-2"}: {in: 5, out: 5},
	}}
	cp := NewCustomPricing(db, time.Hour, slog.Default())
	now := time.Now()

	if _, ok := cp.Cost(context.Background(), "org-1", "ws-1", "acme-llm", 1_000_000, 0, true, now); ok {
		t.Fatal("expected initial miss for acme-llm")
	}
	if got, ok := cp.Cost(context.Background(), "org-1", "ws-1", "m", 1_000_000, 0, true, now); !ok || got != 1 {
		t.Fatalf("want 1, got %v (ok=%v)", got, ok)
	}
	if got, ok := cp.Cost(context.Background(), "org-2", "ws-2", "other", 1_000_000, 0, true, now); !ok || got != 5 {
		t.Fatalf("want 5, got %v (ok=%v)", got, ok)
	}
	callsBefore := db.calls

	db.rows[[3]string{"org-1", "acme-llm", "ws-1"}] = fakeRow{in: 10, out: 10}
	db.rows[[3]string{"org-1", "m", "ws-1"}] = fakeRow{in: 2, out: 2}
	cp.InvalidateOrg("org-1")

	if got, ok := cp.Cost(context.Background(), "org-1", "ws-1", "acme-llm", 1_000_000, 0, true, now); !ok || got != 10 {
		t.Fatalf("want 10 after invalidation, got %v (ok=%v)", got, ok)
	}
	if got, ok := cp.Cost(context.Background(), "org-1", "ws-1", "m", 1_000_000, 0, true, now); !ok || got != 2 {
		t.Fatalf("want 2 after invalidation, got %v (ok=%v)", got, ok)
	}
	// org-2 stayed cached.
	callsAfterOrg1 := db.calls
	if got, ok := cp.Cost(context.Background(), "org-2", "ws-2", "other", 1_000_000, 0, true, now); !ok || got != 5 {
		t.Fatalf("want cached 5 for org-2, got %v (ok=%v)", got, ok)
	}
	if db.calls != callsAfterOrg1 || callsAfterOrg1 != callsBefore+2 {
		t.Fatalf("unexpected query count: before=%d afterOrg1=%d final=%d", callsBefore, callsAfterOrg1, db.calls)
	}
}

func TestCustomPricing_InvalidateDuringLookupDoesNotStoreStale(t *testing.T) {
	var cp *CustomPricing
	db := &fakeDB{row: fakeRow{in: 1, out: 1}}
	db.onQuery = func() {
		if db.calls == 1 {
			cp.InvalidateOrg("org-race")
		}
	}
	cp = NewCustomPricing(db, time.Hour, slog.Default())
	now := time.Now()

	if got, ok := cp.Cost(context.Background(), "org-race", "ws-1", "m", 1_000_000, 0, true, now); !ok || got != 1 {
		t.Fatalf("first call must return fetched rate 1, got %v (ok=%v)", got, ok)
	}
	db.row = fakeRow{in: 9, out: 9}
	if got, ok := cp.Cost(context.Background(), "org-race", "ws-1", "m", 1_000_000, 0, true, now); !ok || got != 9 {
		t.Fatalf("second call must re-query and return 9, got %v (ok=%v)", got, ok)
	}
	if db.calls != 2 {
		t.Fatalf("want 2 queries, got %d", db.calls)
	}
}

func TestCustomPricing_WatchInvalidations(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()

	db := &fakeDB{rows: map[[3]string]fakeRow{
		{"org-1", "m", "ws-1"}: {in: 1, out: 1},
	}}
	cp := NewCustomPricing(db, time.Hour, slog.Default())
	now := time.Now()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go cp.WatchInvalidations(ctx, rdb)

	// Wait for subscriber to register.
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if mr.PubSubNumSub(pricingInvalidateChannel)[pricingInvalidateChannel] > 0 {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}

	if got, ok := cp.Cost(context.Background(), "org-1", "ws-1", "m", 1_000_000, 0, true, now); !ok || got != 1 {
		t.Fatalf("want 1, got %v (ok=%v)", got, ok)
	}
	db.rows[[3]string{"org-1", "m", "ws-1"}] = fakeRow{in: 7, out: 7}

	// Malformed payload is ignored without panicking.
	mr.Publish(pricingInvalidateChannel, "not-json")
	mr.Publish(pricingInvalidateChannel, `{"organization_id":"org-1"}`)

	deadline = time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		got, ok := cp.Cost(context.Background(), "org-1", "ws-1", "m", 1_000_000, 0, true, now)
		if ok && got == 7 {
			return
		}
		time.Sleep(15 * time.Millisecond)
	}
	t.Fatal("cached entry was not evicted after Redis invalidation publish")
}

func TestCustomPricing_PicksPriceInEffectAtSpanTime(t *testing.T) {
	t0 := time.Date(2026, 4, 1, 0, 0, 0, 0, time.UTC)
	t1 := t0.Add(2 * time.Hour)
	db := &fakeDB{row: fakeRow{
		in:    1,
		out:   2,
		froms: []time.Time{t0, t1},
		ins:   []float64{1, 100},
		outs:  []float64{2, 200},
	}}
	cp := NewCustomPricing(db, time.Hour, slog.Default())

	for _, tc := range []struct {
		name string
		at   time.Time
		want float64
	}{
		{"before first", t0.Add(-time.Minute), 1},
		{"between", t0.Add(time.Minute), 1},
		{"at second", t1, 100},
		{"after second", t1.Add(time.Minute), 100},
	} {
		got, ok := cp.Cost(context.Background(), "org-1", "ws-1", "acme", 1_000_000, 0, true, tc.at)
		if !ok || got != tc.want {
			t.Fatalf("%s: want %v, got %v (ok=%v)", tc.name, tc.want, got, ok)
		}
	}
	if db.calls != 1 {
		t.Fatalf("want 1 DB query across all instants, got %d", db.calls)
	}
}

func TestCustomPricing_NoHistoryUsesColumns(t *testing.T) {
	db := &fakeDB{row: fakeRow{in: 4, out: 8}}
	cp := NewCustomPricing(db, time.Hour, slog.Default())
	got, ok := cp.Cost(context.Background(), "org-1", "ws-1", "acme", 1_000_000, 500_000, true, time.Now())
	if !ok || got != 8 {
		t.Fatalf("want 8, got %v (ok=%v)", got, ok)
	}
}

// A span is priced with the price in effect at its start: the latest one that
// began by then, else the earliest. One lookup serves every instant, so a
// price that begins while the entry is cached applies from its start.
func TestTokenCost_CustomPriceInEffectAtSpanStart(t *testing.T) {
	first := time.Date(2026, 4, 1, 0, 0, 0, 0, time.UTC)
	second := first.Add(2 * time.Hour)
	db := &fakeDB{row: fakeRow{
		in:    1,
		out:   2,
		froms: []time.Time{first, second},
		ins:   []float64{1, 100},
		outs:  []float64{2, 200},
	}}
	p := newTestPricer(t, db)
	for _, tc := range []struct {
		name string
		at   time.Time
		want float64
	}{
		{"before the first price", first.Add(-time.Minute), 3},
		{"under the first price", second.Add(-time.Microsecond), 3},
		{"at the start of the second price", second, 300},
		{"under the second price", second.Add(time.Hour), 300},
	} {
		ctx := WithPricedAt(observePricingContext(), tc.at)
		if got, ok := p.TokenCost(ctx, "org", "custom", 1_000_000, 1_000_000, "project"); !ok || !nearCost(got, tc.want) {
			t.Errorf("%s: got %v ok=%v, want %v", tc.name, got, ok, tc.want)
		}
	}
	// A span that carries no time is priced at the clock.
	freezeClock(t, second)
	if got, ok := p.TokenCost(observePricingContext(), "org", "custom", 1_000_000, 0, "project"); !ok || !nearCost(got, 100) {
		t.Errorf("no span time: got %v ok=%v, want 100", got, ok)
	}
	if db.calls != 1 {
		t.Errorf("want one lookup for every instant, got %d", db.calls)
	}
}

// The arrays customPricingQuery returns decode into the entry's fields, empty
// ones included, in both wire formats.
func TestCustomPricing_DatedPricesDecode(t *testing.T) {
	m := pgtype.NewMap()
	for _, format := range []int16{pgx.BinaryFormatCode, pgx.TextFormatCode} {
		for _, n := range []int{0, 2} {
			froms := []time.Time{time.Unix(1_700_000_000, 0), time.Unix(1_800_000_000, 1000)}[:n]
			rates := []float64{0.25, 100}[:n]
			var e customEntry
			for _, column := range []struct {
				oid       uint32
				sent, got any
			}{
				{pgtype.TimestamptzArrayOID, froms, &e.froms},
				{pgtype.Float8ArrayOID, rates, &e.ins},
				{pgtype.Float8ArrayOID, rates, &e.outs},
			} {
				raw, err := m.Encode(column.oid, format, column.sent, nil)
				if err != nil {
					t.Fatal(err)
				}
				if err := m.Scan(column.oid, format, raw, column.got); err != nil {
					t.Fatalf("format %d, %d prices: %v", format, n, err)
				}
			}
			if len(e.froms) != n || len(e.ins) != n || len(e.outs) != n {
				t.Fatalf("format %d: decoded %+v, want %d prices", format, e, n)
			}
			if n > 0 && (!e.froms[1].Equal(froms[1]) || e.outs[1] != 100) {
				t.Fatalf("format %d: decoded %+v", format, e)
			}
		}
	}
}

// A database that refuses the price history still prices by the model's own
// rates, and the history is asked for again after errTTL.
func TestCustomPricing_OwnRatesWithoutPriceHistory(t *testing.T) {
	db := &fakeDB{row: fakeRow{in: 4, out: 8}, refuse: "model_hub_customaimodelprice"}
	cp := NewCustomPricing(db, time.Hour, slog.Default())
	if got, ok := cp.Cost(context.Background(), "org", "ws", "m", 1_000_000, 500_000, true, time.Now()); !ok || !nearCost(got, 8) {
		t.Fatalf("got %v ok=%v, want 8", got, ok)
	}
	if e := cp.cache[cp.cacheKey("org", "ws", "m")]; time.Until(e.expires) > errTTL {
		t.Fatalf("own rates cached for %v, want at most %v", time.Until(e.expires), errTTL)
	}
}
