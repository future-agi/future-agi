package server

import (
	"context"
	"path/filepath"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
)

// TestTrajectoryStatsAbsentWhileDormant: with dedup off the server reports no
// trajectory section, so /healthz is the dev body.
func TestTrajectoryStatsAbsentWhileDormant(t *testing.T) {
	writer := newTestWriter(t)
	plain := New(Config{}, writer, nil, NoopUsageEmitter{}, NoopMetering{})
	if _, ok := plain.TrajectoryStats(); ok {
		t.Fatal("no WithTrajectory: no trajectory section")
	}
	off := New(Config{}, writer, nil, NoopUsageEmitter{}, NoopMetering{}, WithTrajectory(trajectory.Config{}, nil))
	if _, ok := off.TrajectoryStats(); ok {
		t.Fatal("dedup off: no trajectory section")
	}
	// canary with no project cannot dedup anything: still dormant.
	canary := New(Config{}, writer, nil, NoopUsageEmitter{}, NoopMetering{},
		WithTrajectory(trajectory.Config{Mode: trajectory.ModeCanary}, nil))
	if _, ok := canary.TrajectoryStats(); ok {
		t.Fatal("canary without projects: no trajectory section")
	}
}

// TestTrajectoryStatsCountExtractedAndFallbackSpans: the counters an operator
// report turns into the inline-fallback and seen Redis error rates.
//   - an open gate: extracted spans are counted, nothing falls back;
//   - the gate closes between conversion and drain: counted as gate_closed;
//   - a failed trajectory_items insert: counted as items_failed plus one items
//     insert failure.
func TestTrajectoryStatsCountExtractedAndFallbackSpans(t *testing.T) {
	ch := &fakeTrajectoryCH{}
	f := newTrajFixture(t, trajectory.Config{Mode: trajectory.ModeOn}, ch, true)

	postTrajOTLP(t, f.srv, trajTestOID, trajTestPID, agentTurn(t, 1))
	f.srv.drainNow(context.Background())
	st, ok := f.srv.TrajectoryStats()
	if !ok {
		t.Fatal("dedup on: the trajectory section must be reported")
	}
	if st.Mode != "on" || st.Gate != "open" {
		t.Fatalf("mode=%q gate=%q", st.Mode, st.Gate)
	}
	if st.ExtractedSpans < 1 {
		t.Fatalf("extracted spans %d, want >= 1", st.ExtractedSpans)
	}
	for reason, n := range st.InlineFallbackSpans {
		if n != 0 {
			t.Fatalf("clean drain: %s = %d", reason, n)
		}
	}
	if st.Seen == nil || st.Seen.RedisOps == 0 {
		t.Fatalf("the seen store's Redis round trips must be counted: %+v", st.Seen)
	}
	if st.Seen.RedisErrors != 0 {
		t.Fatalf("redis errors %d on a healthy Redis", st.Seen.RedisErrors)
	}
	extracted := st.ExtractedSpans

	// Gate closes after conversion.
	postTrajOTLP(t, f.srv, trajTestOID, trajTestPID, agentTurn(t, 2))
	ch.setMissing("tool_def_hashes")
	f.gate.Check(context.Background())
	f.srv.drainNow(context.Background())
	st, _ = f.srv.TrajectoryStats()
	closed := st.InlineFallbackSpans["gate_closed"]
	if closed < 1 || st.ExtractedSpans-extracted != closed {
		t.Fatalf("gate_closed=%d, extracted delta=%d: every span of the drain falls back", closed, st.ExtractedSpans-extracted)
	}
	if st.Gate != "closed" || st.GateReason == "" {
		t.Fatalf("gate=%q reason=%q", st.Gate, st.GateReason)
	}

	// Items insert fails.
	ch.setMissing()
	f.gate.Check(context.Background())
	ch.mu.Lock()
	ch.failTrajItem = true
	ch.mu.Unlock()
	postTrajOTLP(t, f.srv, trajTestOID, trajTestPID, agentTurn(t, 3))
	f.srv.drainNow(context.Background())
	st, _ = f.srv.TrajectoryStats()
	if st.ItemsInsertFailures != 1 || st.InlineFallbackSpans["items_failed"] < 1 {
		t.Fatalf("items failures=%d items_failed=%d", st.ItemsInsertFailures, st.InlineFallbackSpans["items_failed"])
	}
}

// TestSeenStatsCountRedisErrorsAgainstOps: a Redis outage is counted in both
// redis_errors and redis_ops, so the error rate has a denominator.
func TestSeenStatsCountRedisErrorsAgainstOps(t *testing.T) {
	ch := &fakeTrajectoryCH{}
	f := newTrajFixture(t, trajectory.Config{Mode: trajectory.ModeOn}, ch, true)
	f.mr.Close()
	postTrajOTLP(t, f.srv, trajTestOID, trajTestPID, agentTurn(t, 1))
	f.srv.drainNow(context.Background())
	st, _ := f.srv.TrajectoryStats()
	if st.Seen == nil || st.Seen.RedisErrors == 0 || st.Seen.RedisOps < st.Seen.RedisErrors {
		t.Fatalf("seen stats %+v: errors must be counted within ops", st.Seen)
	}
}

func newTestWriter(t *testing.T) *chwriter.Writer {
	t.Helper()
	w, err := chwriter.New(chwriter.Config{URL: "http://127.0.0.1:1", DeadLetterFile: filepath.Join(t.TempDir(), "dl.jsonl")})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { w.Close() })
	return w
}
