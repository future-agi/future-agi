package logging

import (
	"context"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

func folderSpool(t *testing.T) *logspool.DirStore {
	t.Helper()
	return folderSpoolIn(t, t.TempDir())
}

func folderSpoolIn(t *testing.T, path string) *logspool.DirStore {
	t.Helper()
	store, _ := openFolderSpool(t, path)
	return store
}

// openFolderSpool is folderSpoolIn, with what ends it before the next one opens.
func openFolderSpool(t *testing.T, path string) (*logspool.DirStore, *statedir.Root) {
	t.Helper()
	root, err := statedir.Open(path, 64<<20)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { root.Close() })
	dir, err := root.Dir("logs", 100)
	if err != nil {
		t.Fatal(err)
	}
	refused, err := root.Dir("logs-refused", 100)
	if err != nil {
		t.Fatal(err)
	}
	return logspool.NewDirStore(dir, refused, "monthly"), root
}

// bothSpools runs test with a spool in a folder and with one in Redis.
func bothSpools(t *testing.T, test func(t *testing.T, store logspool.Spool)) {
	t.Run("folder", func(t *testing.T) { test(t, folderSpool(t)) })
	t.Run("Redis", func(t *testing.T) { test(t, spoolForTest(t)) })
}

// uncertain is how many batches the webhook may have although they wait.
func uncertain(t *testing.T, store logspool.Spool) int {
	t.Helper()
	ids, err := store.Unsure(context.Background())
	if err != nil {
		t.Error(err)
	}
	return len(ids)
}

// sendUnsure is one SendUnsure of f under the lease of store.
func sendUnsure(t *testing.T, f *LogFlusher, store logspool.Spool) bool {
	t.Helper()
	ctx := context.Background()
	lease, err := store.Acquire(ctx)
	if err != nil || lease == nil {
		t.Fatalf("no lease: %v", err)
	}
	defer lease.Release(ctx)
	return f.SendUnsure(ctx, lease)
}

func openJournal(t *testing.T, path string) *logspool.Journal {
	t.Helper()
	j, err := logspool.OpenJournal(statedir.Share{Path: path, MaxBytes: 1 << 20})
	if err != nil {
		t.Fatal(err)
	}
	return j
}

// journalText is what the journal holds on the disk now.
func journalText(t *testing.T, path string) string {
	t.Helper()
	files, err := filepath.Glob(filepath.Join(path, "*"))
	if err != nil {
		t.Fatal(err)
	}
	var text strings.Builder
	for _, file := range files {
		raw, err := os.ReadFile(file)
		if err != nil {
			t.Fatal(err)
		}
		text.Write(raw)
	}
	return text.String()
}

// The first flusher is never closed: its gateway was killed.
func TestLogsThatWaitedInAKilledGatewayAreDeliveredByTheNext(t *testing.T) {
	path := t.TempDir()
	store := folderSpool(t)
	wh := newSpoolWebhook(t, http.StatusOK)
	killed := NewLogFlusher(wh.URL, spoolTestSecret, time.Hour, 100)
	killed.SetSpool(store, spoolTestKey)
	killed.SetJournal(openJournal(t, path))
	killed.Enqueue(spoolRecord("req-1"))
	killed.flush()
	killed.Enqueue(spoolRecord("req-2"))
	killed.Enqueue(spoolRecord("req-3"))
	if text := journalText(t, path); !strings.Contains(text, "req-3") || strings.Contains(text, "synthetic") {
		t.Fatalf("the copy must hold the log without bodies, headers and credentials: %s", text)
	}

	journal := openJournal(t, path)
	if n, err := journal.Recover(context.Background(), store, spoolTestKey); n.Logs != 2 || err != nil {
		t.Fatalf("recovered %+v, %v; want the 2 that were not delivered", n, err)
	}
	f := spooledFlusher(t, wh.URL, store, 100)
	f.SetJournal(journal)
	f.drain(context.Background())
	if got := wh.requestIDs(); !reflect.DeepEqual(got, []string{"req-1", "req-2", "req-3"}) {
		t.Fatalf("the control plane got %v, want each log once", got)
	}
}

// A request and its late cost have one request id. Each has a copy of its own, and is
// held on its own.
func TestALateCostHasItsOwnCopy(t *testing.T) {
	path := t.TempDir()
	store := folderSpool(t)
	wh := newSpoolWebhook(t, http.StatusOK)
	killed := NewLogFlusher(wh.URL, spoolTestSecret, time.Hour, 100)
	killed.SetSpool(store, spoolTestKey)
	killed.SetJournal(openJournal(t, path))
	request, late := spoolRecord("req-1"), spoolRecord("req-1")
	late.SettlesRequest = true
	killed.Enqueue(request)
	defer killed.HoldNew(func() {})()
	killed.Enqueue(late)
	killed.flush()
	if got := wh.requestIDs(); !reflect.DeepEqual(got, []string{"req-1"}) {
		t.Fatalf("the control plane got %v, want the request without its late cost", got)
	}
	killed.journal.Flush(context.Background())

	journal := openJournal(t, path)
	if n, err := journal.Recover(context.Background(), store, spoolTestKey); n.Logs != 1 || err != nil {
		t.Fatalf("recovered %+v, %v; want the late cost", n, err)
	}
	if text := journalText(t, path); text != "" {
		t.Errorf("the copy is still there: %s", text)
	}
	batches, err := store.Oldest(context.Background(), 10)
	if err != nil || len(batches) != 1 || !strings.Contains(string(batches[0].Batch.Entries[0]), `"settles_request":true`) {
		t.Errorf("%+v waits (%v), want the late cost", batches, err)
	}

	both := openJournal(t, path)
	f := NewLogFlusher(wh.URL, spoolTestSecret, time.Hour, 100)
	f.SetJournal(both)
	f.Enqueue(request)
	f.Enqueue(late)
	if n, err := openJournal(t, path).Recover(context.Background(), store, spoolTestKey); n.Logs != 2 || err != nil {
		t.Errorf("recovered %+v, %v; want both", n, err)
	}
}

// A copy that outlives its log would be sent once more after a restart.
func TestTheCopyOfALogEndsWithTheLog(t *testing.T) {
	for name, leave := range map[string]func(*LogFlusher, *spoolWebhook){
		"delivered": func(f *LogFlusher, _ *spoolWebhook) { f.flush() },
		"spooled after the retries": func(f *LogFlusher, wh *spoolWebhook) {
			wh.set(http.StatusServiceUnavailable, "")
			for i := 0; i <= maxFlushRetries; i++ {
				f.flush()
			}
		},
		"refused as malformed": func(f *LogFlusher, wh *spoolWebhook) {
			wh.set(http.StatusBadRequest, "invalid_log_batch")
			f.flush()
		},
		"refused at the stop": func(f *LogFlusher, wh *spoolWebhook) {
			wh.set(http.StatusBadRequest, "invalid_log_batch")
			f.Close(context.Background())
		},
		"spooled at the stop": func(f *LogFlusher, wh *spoolWebhook) {
			wh.set(http.StatusServiceUnavailable, "")
			f.Close(context.Background())
		},
	} {
		t.Run(name, func(t *testing.T) {
			path := t.TempDir()
			wh := newSpoolWebhook(t, http.StatusOK)
			f := spooledFlusher(t, wh.URL, folderSpool(t), 100)
			f.SetJournal(openJournal(t, path))
			f.Enqueue(spoolRecord("req-1"))
			if journalText(t, path) == "" {
				t.Fatal("no copy while the log waits")
			}
			leave(f, wh)
			f.journal.Flush(context.Background())
			if text := journalText(t, path); text != "" {
				t.Fatalf("the copy is still there: %s", text)
			}
		})
	}
}

// Without a spool the buffer refuses logs when it is full: they are lost and
// counted, and must not come back after a restart.
func TestADroppedLogHasNoCopy(t *testing.T) {
	path := t.TempDir()
	wh := newSpoolWebhook(t, http.StatusServiceUnavailable)
	f := NewLogFlusher(wh.URL, spoolTestSecret, time.Hour, 1) // holds 2
	f.SetJournal(openJournal(t, path))
	for _, id := range []string{"req-1", "req-2", "req-3"} {
		f.Enqueue(spoolRecord(id))
	}
	f.journal.Flush(context.Background())
	if f.Dropped() != 1 {
		t.Fatalf("dropped %d logs, want 1", f.Dropped())
	}
	s := folderSpool(t)
	if n, err := openJournal(t, path).Recover(context.Background(), s, spoolTestKey); n.Logs != 2 || err != nil {
		t.Fatalf("recovered %+v, %v; want the 2 that waited", n, err)
	}
}
