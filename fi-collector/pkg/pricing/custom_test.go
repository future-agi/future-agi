package pricing

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
)

type fakeRow struct {
	in, out float64
	err     error
}

func (r fakeRow) Scan(dest ...any) error {
	if r.err != nil {
		return r.err
	}
	*(dest[0].(*float64)) = r.in
	*(dest[1].(*float64)) = r.out
	return nil
}

type fakeDB struct {
	row   fakeRow
	calls int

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
	if err := ctx.Err(); err != nil {
		return fakeRow{err: err}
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
			got, ok := cp.Cost(context.Background(), "org-1", "ws-1", "acme-model", tc.input, tc.output, true)
			if !ok || got < tc.want-1e-9 || got > tc.want+1e-9 {
				t.Fatalf("want %v USD, got %v (found=%v)", tc.want, got, ok)
			}
		})
	}
	// The same cached settings retain their legacy interpretation outside Observe.
	if got, ok := cp.Cost(context.Background(), "org-1", "ws-1", "acme-model", 1_000_000, 0, false); !ok || got != 2500 {
		t.Fatalf("non-Observe control: want 2500 USD, got %v (found=%v)", got, ok)
	}
}

func TestCustomPricing_CachesPositiveAndNegative(t *testing.T) {
	db := &fakeDB{row: fakeRow{in: 1, out: 1}}
	cp := NewCustomPricing(db, time.Hour, slog.Default())
	cp.Cost(context.Background(), "org-1", "ws-1", "m", 10, 10, true)
	cp.Cost(context.Background(), "org-1", "ws-1", "m", 10, 10, true)
	if db.calls != 1 {
		t.Fatalf("positive result must be cached, got %d queries", db.calls)
	}

	// Not-found is cached too (Django cached {"not_found": True} for 24h).
	db2 := &fakeDB{row: fakeRow{err: pgx.ErrNoRows}}
	cp2 := NewCustomPricing(db2, time.Hour, slog.Default())
	if _, ok := cp2.Cost(context.Background(), "org-2", "ws-2", "ghost", 10, 10, true); ok {
		t.Fatal("missing custom model must return ok=false")
	}
	cp2.Cost(context.Background(), "org-2", "ws-2", "ghost", 10, 10, true)
	if db2.calls != 1 {
		t.Fatalf("negative result must be cached, got %d queries", db2.calls)
	}
}

func TestCustomPricing_DBErrorCachedBriefly(t *testing.T) {
	db := &fakeDB{row: fakeRow{err: errors.New("conn refused")}}
	cp := NewCustomPricing(db, time.Hour, slog.Default())
	if _, ok := cp.Cost(context.Background(), "org-3", "ws-3", "m", 10, 10, true); ok {
		t.Fatal("db error must yield ok=false")
	}
	// Second immediate call must be served from the short error-TTL cache
	// entry, not re-query the DB.
	if _, ok := cp.Cost(context.Background(), "org-3", "ws-3", "m", 10, 10, true); ok {
		t.Fatal("db error must yield ok=false")
	}
	if db.calls != 1 {
		t.Fatalf("transient error must be cached for errTTL, got %d queries", db.calls)
	}

	// Age the cached error entry past errTTL (in-package access to cp.cache)
	// and confirm the next call re-queries rather than serving the stale
	// error entry forever.
	key := "org-3" + "\x00" + "ws-3" + "\x00" + "m"
	cp.mu.Lock()
	e, cached := cp.cache[key]
	e.expires = time.Now().Add(-time.Second)
	cp.cache[key] = e
	cp.mu.Unlock()
	if !cached {
		t.Fatalf("error entry not cached under %q", key)
	}

	if _, ok := cp.Cost(context.Background(), "org-3", "ws-3", "m", 10, 10, true); ok {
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
	if _, ok := cp.Cost(context.Background(), "org-log", "ws-log", model, 10, 10, true); ok {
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

	c, ok := cp.Cost(cancelledCtx, "org-detach", "ws-detach", "m", 10, 10, true)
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
	if _, ok := cp.Cost(context.Background(), "org-new", "ws-new", "m", 10, 10, true); !ok {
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
				got, ok := cp.Cost(context.Background(), "org", ws, "m", 1000, 0, true)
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
	if got, ok := cp.Cost(context.Background(), "org", "", "m", 1000, 0, true); ok || db.calls != 0 {
		t.Fatalf("workspace-less lookup: got %v ok=%v after %d queries", got, ok, db.calls)
	}
}
