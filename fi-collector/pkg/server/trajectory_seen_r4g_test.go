package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
	"github.com/redis/go-redis/v9"
)

// seenR4Clock is the seen store's clock; the delayed ClickHouse
// acknowledgement moves it across a generation boundary.
type seenR4Clock struct {
	mu sync.Mutex
	t  time.Time
}

func (c *seenR4Clock) now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.t
}

func (c *seenR4Clock) set(t time.Time) {
	c.mu.Lock()
	c.t = t
	c.mu.Unlock()
}

const seenR4GenLen = 12 * time.Hour // R for the 24h default reuse age

func seenR4Gen(t time.Time) int64 { return t.Unix() / int64(seenR4GenLen/time.Second) }

// delayedAckCH wraps the ClickHouse double: before it acknowledges a
// trajectory_items insert, the seen clock moves to persisted_at + R, i.e. the
// insert completes one generation after the stamp it wrote.
func delayedAckCH(inner http.Handler, clock *seenR4Clock, t *testing.T) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.Contains(r.URL.Query().Get("query"), "INTO trajectory_items") {
			body, _ := io.ReadAll(r.Body)
			line, _, _ := bytes.Cut(bytes.TrimSpace(body), []byte("\n"))
			var row map[string]any
			if err := json.Unmarshal(line, &row); err != nil {
				t.Errorf("trajectory_items row: %v", err)
			} else if at, err := time.Parse("2006-01-02 15:04:05.000000", row["persisted_at"].(string)); err != nil {
				t.Errorf("persisted_at: %v", err)
			} else {
				clock.set(at.Add(seenR4GenLen))
			}
			r.Body = io.NopCloser(bytes.NewReader(body))
		}
		inner.ServeHTTP(w, r)
	})
}

type seenR4Fixture struct {
	srv   *Server
	ch    *fakeTrajectoryCH
	mr    *miniredis.Miniredis
	clock *seenR4Clock
}

func newSeenR4Fixture(t *testing.T) *seenR4Fixture {
	t.Helper()
	ch := &fakeTrajectoryCH{}
	clock := &seenR4Clock{t: time.Now().UTC()}
	chSrv := httptest.NewServer(delayedAckCH(ch.handler(), clock, t))
	t.Cleanup(chSrv.Close)
	writer, err := chwriter.New(chwriter.Config{
		URL: chSrv.URL, Database: "default", Table: "spans", MaxRetries: 1,
		DeadLetterFile: filepath.Join(t.TempDir(), "dlq.jsonl"),
	})
	if err != nil {
		t.Fatalf("chwriter.New: %v", err)
	}
	t.Cleanup(func() { _ = writer.Close() })
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	seen := trajectory.NewSeenStoreWithOptions(rdb, trajectory.SeenOptions{
		LRUSize: 10_000, MaxReuseAge: 2 * seenR4GenLen, ProjectMaxReuseAge: 2 * seenR4GenLen,
		MemoryProbe: func(context.Context) (int64, int64, error) { return 1 << 20, 128 << 20, nil },
		Now:         clock.now,
	})
	cfg := trajectory.Config{Mode: trajectory.ModeOn, PreviewMaxBytes: 128}.Normalize()
	gate := newTestGate(t, writer, rdb, newTestClock(), nil, true)
	srv := New(Config{BatchMaxRows: 100, BatchMaxAge: time.Minute}, writer, nil, NoopUsageEmitter{}, NoopMetering{},
		WithLogger(slog.New(slog.NewTextHandler(io.Discard, nil))),
		WithTrajectory(cfg, seen), WithTrajectoryGate(gate),
	)
	return &seenR4Fixture{srv: srv, ch: ch, mr: mr, clock: clock}
}

func (f *seenR4Fixture) postTurn(t *testing.T, pid, oid string) {
	t.Helper()
	msgs := []map[string]any{
		{"role": "system", "content": "System prompt " + strings.Repeat("rules ", 100)},
		{"role": "user", "content": "Hello turn 1 " + strings.Repeat("x", 200)},
	}
	postTrajOTLP(t, f.srv, oid, pid, makeAgentHTTPReq(t, pid, oid, "sess-1", 0x01, 0x01, msgs, "Reply turn 1"))
	f.srv.drainNow(context.Background())
}

// F4: through the real server drain, the seen generation marked after a
// durable trajectory_items insert is the generation of the row's persisted_at,
// even when ClickHouse acknowledges one generation later. A failed insert
// marks nothing.
func TestSeenF4PersistedAtGenerationSurvivesDelayedInsert(t *testing.T) {
	const (
		pid = "11111111-1111-4111-8111-111111111111"
		oid = "99999999-9999-4999-8999-999999999999"
	)
	t.Run("delayed_ack", func(t *testing.T) {
		f := newSeenR4Fixture(t)
		f.postTurn(t, pid, oid)
		rows := insertsInto(f.ch.snapshot(), trajectory.ItemsTable)
		if len(rows) == 0 || len(rows[0].Rows) == 0 {
			t.Fatal("no trajectory_items rows were inserted")
		}
		epoch, err := f.mr.Get(trajectory.SeenEpochKey)
		if err != nil {
			t.Fatalf("store epoch: %v", err)
		}
		for _, row := range rows[0].Rows {
			at, err := time.Parse("2006-01-02 15:04:05.000000", row["persisted_at"].(string))
			if err != nil {
				t.Fatalf("persisted_at: %v", err)
			}
			g := seenR4Gen(at)
			if seenR4Gen(f.clock.now()) != g+1 {
				t.Fatalf("fixture: mark-time generation %d, want %d", seenR4Gen(f.clock.now()), g+1)
			}
			scope, hash := row["scope_id"].(string), row["item_hash"].(string)
			if v := f.mr.HGet(trajectory.SeenKey(pid, epoch, scope, g), hash); v == "" {
				t.Fatalf("item %s/%s not marked in persisted_at generation %d", scope, hash, g)
			}
			if v := f.mr.HGet(trajectory.SeenKey(pid, epoch, scope, g+1), hash); v != "" {
				t.Fatalf("item %s/%s marked in acknowledgement generation %d (%q)", scope, hash, g+1, v)
			}
		}
	})
	t.Run("failed_insert", func(t *testing.T) {
		f := newSeenR4Fixture(t)
		f.ch.mu.Lock()
		f.ch.failTrajItem = true
		f.ch.mu.Unlock()
		f.postTurn(t, pid, oid)
		if _, attempts := f.ch.counts(); attempts == 0 {
			t.Fatal("fixture: no trajectory_items insert was attempted")
		}
		for _, k := range f.mr.Keys() {
			if strings.HasPrefix(k, "traj:seen:v2:"+pid+":") {
				t.Fatalf("failed insert marked seen key %s", k)
			}
		}
	})
}
