package server

import (
	"context"
	"io"
	"log/slog"
	"net/http/httptest"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
	"github.com/redis/go-redis/v9"
)

// TestDrainRecordsSeenAtPersistedAt: a drain records its new items in the seen
// store in the generation of the persisted_at stamp written to
// trajectory_items, not in the generation of the seen store's clock when the
// insert returned. The seen store's clock runs ten days ahead here, so the two
// generations differ.
func TestDrainRecordsSeenAtPersistedAt(t *testing.T) {
	ch := &fakeTrajectoryCH{}
	chSrv := httptest.NewServer(ch.handler())
	t.Cleanup(chSrv.Close)
	writer, err := chwriter.New(chwriter.Config{
		URL: chSrv.URL, Database: "default", Table: "spans", MaxRetries: 1,
		DeadLetterFile: filepath.Join(t.TempDir(), "dlq.jsonl"),
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { writer.Close() })
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	log := slog.New(slog.NewTextHandler(io.Discard, nil))

	const reuseAge = 2 * time.Hour
	genLen := int64((reuseAge / 2) / time.Second)
	skew := 10 * 24 * time.Hour
	seen := trajectory.NewSeenStoreWithOptions(rdb, trajectory.SeenOptions{
		LRUSize: 10_000, MaxReuseAge: reuseAge, Logger: log,
		Now: func() time.Time { return time.Now().Add(skew) },
		// miniredis has no INFO memory section; shared seen writes need a
		// validated sample (as newMiniRedisSeenStore supplies).
		MemoryProbe: func(context.Context) (int64, int64, error) { return 1 << 20, 128 << 20, nil },
	})
	cfg := trajectory.Config{Mode: trajectory.ModeOn, PreviewMaxBytes: 128}.Normalize()
	srv := New(Config{BatchMaxRows: 100, BatchMaxAge: time.Minute}, writer, nil, NoopUsageEmitter{}, NoopMetering{},
		WithLogger(log), WithTrajectory(cfg, seen),
		WithTrajectoryGate(newTestGate(t, writer, rdb, newTestClock(), log, true)))

	postTrajOTLP(t, srv, trajTestOID, trajTestPID, agentTurn(t, 1))
	srv.drainNow(context.Background())

	items := insertsInto(ch.snapshot(), trajectory.ItemsTable)
	if len(items) == 0 || len(items[0].Rows) == 0 {
		t.Fatal("no trajectory_items insert; the drain did not extract")
	}
	wantGens := map[int64]bool{}
	for _, row := range items[0].Rows {
		at, err := time.Parse("2006-01-02 15:04:05.000000", row["persisted_at"].(string))
		if err != nil {
			t.Fatalf("persisted_at %v: %v", row["persisted_at"], err)
		}
		wantGens[at.Unix()/genLen] = true
	}
	if len(wantGens) != 1 {
		t.Fatalf("one drain must stamp one persisted_at, got generations %v", wantGens)
	}

	prefix := "traj:seen:v2:" + trajTestPID + ":"
	var keys []string
	for _, k := range mr.Keys() {
		if strings.HasPrefix(k, prefix) {
			keys = append(keys, k)
		}
	}
	if len(keys) == 0 {
		t.Fatalf("no seen keys written; keys=%v", mr.Keys())
	}
	skewedGen := time.Now().Add(skew).Unix() / genLen
	for _, k := range keys {
		gen, err := strconv.ParseInt(k[strings.LastIndexByte(k, ':')+1:], 10, 64)
		if err != nil {
			t.Fatalf("key %q: %v", k, err)
		}
		if !wantGens[gen] {
			t.Fatalf("seen key %q is in generation %d, want the persisted_at generation %v (store clock generation %d)",
				k, gen, wantGens, skewedGen)
		}
	}
}
