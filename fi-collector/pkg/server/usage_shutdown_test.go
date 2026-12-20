package server

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
)

// heldUsage is the real buffered emitter whose EmitStorageBatch calls block
// until release is closed (entered is closed when the first one blocks), so
// a usage worker can be held inside a job past the shutdown wait. Every
// other method, the shutdown loss counters included, is the real emitter's.
type heldUsage struct {
	*auth.UsageEmitter
	entered     chan struct{}
	release     chan struct{}
	enterOnce   sync.Once
	releaseOnce sync.Once
}

func (u *heldUsage) EmitStorageBatch(ctx context.Context, recs []auth.StorageUsageRecord) []auth.StorageEmitResult {
	u.enterOnce.Do(func() { close(u.entered) })
	<-u.release
	return u.UsageEmitter.EmitStorageBatch(ctx, recs)
}

func (u *heldUsage) letGo() { u.releaseOnce.Do(func() { close(u.release) }) }

// shutdownPod is one pod with a single usage worker over a real buffered
// emitter that logs to usageLogs, the pod itself logging to podLogs.
func shutdownPod(t *testing.T, queue int) (e *billingEnv, pod *Server, usage *heldUsage, usageLogs, podLogs *lockedBuffer) {
	t.Helper()
	e = newBillingEnv(t)
	usageLogs, podLogs = &lockedBuffer{}, &lockedBuffer{}
	e.log = slog.New(slog.NewJSONHandler(podLogs, nil))
	usage = &heldUsage{
		UsageEmitter: auth.NewBufferedUsageEmitter(e.rdb, nil, slog.New(slog.NewJSONHandler(usageLogs, nil)), 1000),
		entered:      make(chan struct{}),
		release:      make(chan struct{}),
	}
	pod = e.pod(t, usage, storageCfg(), func(c *Config) { c.UsageQueueDepth, c.UsageWorkers = queue, 1 })
	// Registered after the env, so it runs before Redis is closed: the held
	// worker is let go and joined, then the emitter is closed.
	t.Cleanup(func() {
		usage.letGo()
		pod.usageWG.Wait()
		usage.Close()
	})
	pod.startUsageWorkers()
	return e, pod, usage, usageLogs, podLogs
}

// postDrain sends one single-trace storage-mode request and drains it, so
// the drain hands one usage job with one claimed record to the workers.
func postDrain(t *testing.T, pod *Server, trace byte) {
	t.Helper()
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, trace, 0x01, withQuestion(fmt.Sprintf("q%d", trace)), "r", nil))
	pod.drainNow(context.Background())
}

func jsonLines(t *testing.T, raw string) []map[string]any {
	t.Helper()
	var out []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(raw), "\n") {
		if line == "" {
			continue
		}
		var rec map[string]any
		if err := json.Unmarshal([]byte(line), &rec); err != nil {
			t.Fatalf("log line is not JSON: %s", line)
		}
		out = append(out, rec)
	}
	return out
}

// lossLines returns the emitter's "usage loss" lines with reason.
func lossLines(t *testing.T, raw, reason string) []map[string]any {
	t.Helper()
	var out []map[string]any
	for _, rec := range jsonLines(t, raw) {
		if rec["msg"] == "usage loss" && rec["reason"] == reason {
			out = append(out, rec)
		}
	}
	return out
}

// abandonedLines returns the pod's usage_shutdown_abandoned lines with reason.
func abandonedLines(t *testing.T, raw, reason string) []map[string]any {
	t.Helper()
	var out []map[string]any
	for _, rec := range jsonLines(t, raw) {
		if rec["event"] == "usage_shutdown_abandoned" && rec["reason"] == reason {
			out = append(out, rec)
		}
	}
	return out
}

// TestUsageShutdownCountsJobsStillRunningAndQueuedAsLoss: the one usage
// worker is held inside a job's EmitStorageBatch past the shutdown wait and
// two more jobs are queued behind it. With no drain budget and a short join,
// stopUsageWorkers returns without the held job's events written and
// without starting the queued ones; before it returns, the held job's
// claimed record is counted as lost with reason claimed_shutdown_inflight
// and the queued jobs' two as claimed_shutdown_undrained, so the emitter's
// Close reports each with its reason and count.
func TestUsageShutdownCountsJobsStillRunningAndQueuedAsLoss(t *testing.T) {
	_, pod, usage, usageLogs, podLogs := shutdownPod(t, 4)
	postDrain(t, pod, 0x90)
	<-usage.entered // the worker holds job 1
	postDrain(t, pod, 0x91)
	postDrain(t, pod, 0x92)
	if got := len(pod.usageCh); got != 2 {
		t.Fatalf("queued jobs %d, want 2", got)
	}

	returned := make(chan struct{})
	go func() {
		pod.stopUsageWorkers(10*time.Millisecond, 0, 20*time.Millisecond)
		close(returned)
	}()
	select {
	case <-returned:
	case <-time.After(5 * time.Second):
		t.Fatal("stopUsageWorkers did not return while a worker was held")
	}
	if got := len(pod.usageCh); got != 0 {
		t.Fatalf("jobs left queued after shutdown: %d", got)
	}
	if st := pod.UsageStats(); st.Jobs != 0 {
		t.Fatalf("usage stats %+v: no job may have finished while the worker was held", st)
	}
	s := usage.UsageSnapshot()
	if s.ClaimedShutdownInflight != 1 || s.ClaimedShutdownUndrained != 2 || s.Failed != 3 || s.Written != 0 {
		t.Fatalf("usage snapshot %+v, want 1 in-flight and 2 undrained claimed records counted as failed", s)
	}
	in := abandonedLines(t, podLogs.String(), "claimed_shutdown_inflight")
	if len(in) != 1 || in[0]["jobs"] != float64(1) || in[0]["records"] != float64(1) || in[0]["claimed"] != float64(1) || in[0]["level"] != "WARN" {
		t.Fatalf("in-flight shutdown lines %v, want one with 1 job, 1 record, 1 claimed", in)
	}
	un := abandonedLines(t, podLogs.String(), "claimed_shutdown_undrained")
	if len(un) != 1 || un[0]["jobs"] != float64(2) || un[0]["records"] != float64(2) || un[0]["claimed"] != float64(2) {
		t.Fatalf("undrained shutdown lines %v, want one with 2 jobs, 2 records, 2 claimed", un)
	}

	// The worker is still held: Close's final reading reports the loss.
	usage.Close()
	got := lossLines(t, usageLogs.String(), "claimed_shutdown_inflight")
	if len(got) != 1 || got[0]["claimed_failed_delta"] != float64(1) || got[0]["claimed_failed_total"] != float64(1) || got[0]["level"] != "WARN" {
		t.Fatalf("usage loss lines for claimed_shutdown_inflight %v, want one with delta 1", got)
	}
	got = lossLines(t, usageLogs.String(), "claimed_shutdown_undrained")
	if len(got) != 1 || got[0]["claimed_failed_delta"] != float64(2) || got[0]["claimed_failed_total"] != float64(2) {
		t.Fatalf("usage loss lines for claimed_shutdown_undrained %v, want one with delta 2", got)
	}
}

// TestUsageShutdownJoinsAWorkerThatFinishesInTime: a worker held past the
// shutdown wait but let go during the join finishes its job; nothing is
// counted as lost and its event is written.
func TestUsageShutdownJoinsAWorkerThatFinishesInTime(t *testing.T) {
	e, pod, usage, usageLogs, podLogs := shutdownPod(t, 4)
	postDrain(t, pod, 0xa0)
	<-usage.entered
	go func() {
		for !strings.Contains(podLogs.String(), `"event":"usage_shutdown_timeout"`) {
			time.Sleep(time.Millisecond)
		}
		usage.letGo()
	}()
	pod.stopUsageWorkers(10*time.Millisecond, 0, 5*time.Second)
	if st := pod.UsageStats(); st.Jobs != 1 || st.RecordsFailed != 0 {
		t.Fatalf("usage stats %+v, want the held job finished", st)
	}
	if got := len(e.stream(t)); got != 1 {
		t.Fatalf("stream entries %d, want 1", got)
	}
	if s := usage.UsageSnapshot(); s.ClaimedShutdownInflight != 0 || s.ClaimedShutdownUndrained != 0 || s.Failed != 0 {
		t.Fatalf("usage snapshot %+v, want no loss", s)
	}
	usage.Close()
	for _, reason := range []string{"claimed_shutdown_inflight", "claimed_shutdown_undrained"} {
		if got := lossLines(t, usageLogs.String(), reason); len(got) != 0 {
			t.Fatalf("usage loss lines for %s: %v", reason, got)
		}
		if got := abandonedLines(t, podLogs.String(), reason); len(got) != 0 {
			t.Fatalf("shutdown abandoned lines for %s: %v", reason, got)
		}
	}
}

// TestUsageShutdownWithoutTimeoutUnchanged: when the workers finish within
// the wait, shutdown writes every queued job as before, even with no drain
// or join budget, and reports no loss and no timeout.
func TestUsageShutdownWithoutTimeoutUnchanged(t *testing.T) {
	e, pod, usage, usageLogs, podLogs := shutdownPod(t, 4)
	usage.letGo()
	for trace := byte(0xb0); trace < 0xb3; trace++ {
		postDrain(t, pod, trace)
	}
	pod.stopUsageWorkers(5*time.Second, 0, 0)
	if st := pod.UsageStats(); st.Jobs != 3 || st.Records != 3 || st.RecordsFailed != 0 || st.WorkersRunning {
		t.Fatalf("usage stats %+v, want all 3 jobs written", st)
	}
	if got := len(e.stream(t)); got != 3 {
		t.Fatalf("stream entries %d, want 3", got)
	}
	usage.Close()
	if s := usage.UsageSnapshot(); s.ClaimedShutdownInflight != 0 || s.ClaimedShutdownUndrained != 0 || s.Failed != 0 || s.Dropped != 0 {
		t.Fatalf("usage snapshot %+v, want no loss", s)
	}
	for _, rec := range jsonLines(t, usageLogs.String()) {
		if rec["msg"] == "usage loss" {
			t.Fatalf("usage loss line without a timeout: %v", rec)
		}
	}
	logs := podLogs.String()
	for _, event := range []string{"usage_shutdown_timeout", "usage_shutdown_abandoned"} {
		if strings.Contains(logs, `"event":"`+event+`"`) {
			t.Fatalf("%s logged without a timeout: %s", event, logs)
		}
	}
}
