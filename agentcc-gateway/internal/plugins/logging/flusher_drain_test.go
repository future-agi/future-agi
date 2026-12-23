package logging

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/logspool"
)

// pickyWebhook refuses a batch that holds a log it does not like, and keeps
// the ids of those it took.
type pickyWebhook struct {
	*httptest.Server
	mu     sync.Mutex
	refuse func(ids []string, bytes int) (status int, code string) // 0 takes it
	sends  int
	taken  []string
}

func newPickyWebhook(t *testing.T, refuse func(ids []string, bytes int) (int, string)) *pickyWebhook {
	t.Helper()
	wh := &pickyWebhook{refuse: refuse}
	wh.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var batch struct {
			Logs []struct {
				RequestID string `json:"request_id"`
			} `json:"logs"`
		}
		_ = json.Unmarshal(body, &batch)
		var ids []string
		for _, l := range batch.Logs {
			ids = append(ids, l.RequestID)
		}
		wh.mu.Lock()
		defer wh.mu.Unlock()
		wh.sends++
		if status, code := wh.refuse(ids, len(body)); status != 0 {
			w.WriteHeader(status)
			fmt.Fprintf(w, `{"status":false,"code":%q}`, code)
			return
		}
		wh.taken = append(wh.taken, ids...)
	}))
	t.Cleanup(wh.Close)
	return wh
}

func (wh *pickyWebhook) setRefuse(refuse func(ids []string, bytes int) (int, string)) {
	wh.mu.Lock()
	defer wh.mu.Unlock()
	wh.refuse = refuse
}

func (wh *pickyWebhook) got() (sends int, taken []string) {
	wh.mu.Lock()
	defer wh.mu.Unlock()
	taken = slices.Clone(wh.taken)
	slices.Sort(taken)
	return wh.sends, taken
}

func takeAll([]string, int) (int, string) { return 0, "" }

// spoolLogs puts one batch with a log for each id into store.
func spoolLogs(t *testing.T, f *LogFlusher, ids ...string) {
	t.Helper()
	var records []TraceRecord
	for _, id := range ids {
		records = append(records, spoolRecord(id))
	}
	if left, err := f.spoolRecords(records, nil); err != nil || len(left) != 0 {
		t.Fatalf("spool: %d left, %v", len(left), err)
	}
}

func logIDs(prefix string, n int) []string {
	ids := make([]string, n)
	for i := range ids {
		ids[i] = fmt.Sprintf("%s-%04d", prefix, i)
	}
	return ids
}

func TestALogTheWebhookRefusesDoesNotHoldTheOthersUp(t *testing.T) {
	bad := func(ids []string) bool { return slices.Contains(ids, "bad") }
	for name, refuse := range map[string]func(ids []string, bytes int) (int, string){
		"400": func(ids []string, _ int) (int, string) {
			if bad(ids) {
				return http.StatusBadRequest, ""
			}
			return 0, ""
		},
		"400 as malformed": func(ids []string, _ int) (int, string) {
			if bad(ids) {
				return http.StatusBadRequest, invalidLogBatch
			}
			return 0, ""
		},
		"413": func(ids []string, _ int) (int, string) {
			if bad(ids) {
				return http.StatusRequestEntityTooLarge, ""
			}
			return 0, ""
		},
	} {
		t.Run(name, func(t *testing.T) {
			path := t.TempDir()
			store := folderSpoolIn(t, path)
			wh := newPickyWebhook(t, refuse)
			f := spooledFlusher(t, wh.URL, store, 5000)
			good := logIDs("req", 99)
			spoolLogs(t, f, slices.Insert(slices.Clone(good), 40, "bad")...)
			spoolLogs(t, f, "next") // a batch behind it
			f.drain(context.Background())

			if got := pending(t, store); got != 0 {
				t.Errorf("%d batches still wait", got)
			}
			if _, taken := wh.got(); !slices.Equal(taken, append([]string{"next"}, good...)) {
				t.Errorf("the webhook took %d logs, want the other 100, each once", len(taken))
			}
			files, _ := filepath.Glob(filepath.Join(path, "logs-refused", "*.rec"))
			if len(files) != 1 {
				t.Fatalf("%d files in the folder for refused logs, want 1", len(files))
			}
			if raw, err := os.ReadFile(files[0]); err != nil || !strings.Contains(string(raw), `"request_id":"bad"`) || strings.Contains(string(raw), "req-") {
				t.Errorf("the refused log is not the one that was kept: %s", raw)
			}
			if f.Dropped() != 1 {
				t.Errorf("dropped = %d, want 1", f.Dropped())
			}
		})
	}
}

func TestABatchThatIsTooLargeIsSentInParts(t *testing.T) {
	store := folderSpool(t)
	wh := newPickyWebhook(t, func(ids []string, _ int) (int, string) {
		if len(ids) > 10 {
			return http.StatusRequestEntityTooLarge, ""
		}
		return 0, ""
	})
	f := spooledFlusher(t, wh.URL, store, 5000)
	want := logIDs("req", 100)
	spoolLogs(t, f, want...)
	f.drain(context.Background())
	if _, taken := wh.got(); !slices.Equal(taken, want) || pending(t, store) != 0 || f.Dropped() != 0 {
		t.Fatalf("taken %d, waiting %d batches, dropped %d", len(taken), pending(t, store), f.Dropped())
	}
}

// A webhook that refuses everything, for a wrong secret say, is at fault
// itself: nothing is given up, and it is not asked for each log.
func TestAWebhookThatRefusesEverythingLosesNoLog(t *testing.T) {
	store := folderSpool(t)
	wh := newPickyWebhook(t, func([]string, int) (int, string) { return http.StatusBadRequest, "" })
	f := spooledFlusher(t, wh.URL, store, 5000)
	f.noteAccepted(1) // a moment ago, with the old secret
	var want []string
	for b := range 5 {
		ids := logIDs(fmt.Sprintf("batch%d", b), 200)
		spoolLogs(t, f, ids...)
		want = append(want, ids...)
	}
	f.drain(context.Background())
	if sends, _ := wh.got(); sends > 40 {
		t.Errorf("one drain sent %d times", sends)
	}
	f.drain(context.Background())
	wh.setRefuse(takeAll)
	f.drain(context.Background())
	if _, taken := wh.got(); !slices.Equal(taken, want) || f.Dropped() != 0 {
		t.Fatalf("the webhook took %d of %d logs, dropped %d", len(taken), len(want), f.Dropped())
	}
}

// A batch of one log says nothing about whose fault the refusal is. What the
// webhook takes after it does.
func TestARefusedLogAloneIsGivenUpOnceOthersAreTaken(t *testing.T) {
	store := folderSpool(t)
	wh := newPickyWebhook(t, func(ids []string, _ int) (int, string) {
		if slices.Contains(ids, "bad") {
			return http.StatusBadRequest, ""
		}
		return 0, ""
	})
	f := spooledFlusher(t, wh.URL, store, 100)
	f.Enqueue(spoolRecord("bad"))
	f.flush() // refused, and spooled for it
	for range 2 {
		f.drain(context.Background())
		if pending(t, store) != 1 || f.Dropped() != 0 {
			t.Fatalf("given up with nothing else to go by: waiting %d, dropped %d", pending(t, store), f.Dropped())
		}
	}
	f.Enqueue(spoolRecord("good"))
	f.flush()
	f.drain(context.Background())
	if pending(t, store) != 0 || f.Dropped() != 1 {
		t.Fatalf("waiting %d, dropped %d; want the refused log set aside", pending(t, store), f.Dropped())
	}
}

// The webhook goes away in the middle of a batch: the parts it took are not
// sent again.
func TestABatchIsSentOnFromWhereItStopped(t *testing.T) {
	store := folderSpool(t)
	sends := 0
	wh := newPickyWebhook(t, func(ids []string, _ int) (int, string) {
		switch sends++; {
		case len(ids) > 25:
			return http.StatusRequestEntityTooLarge, ""
		case sends > 4: // of 100, of 50, two of 25, and no more
			return http.StatusServiceUnavailable, ""
		}
		return 0, ""
	})
	f := spooledFlusher(t, wh.URL, store, 5000)
	want := logIDs("req", 100)
	spoolLogs(t, f, want...)
	f.drain(context.Background())
	if _, taken := wh.got(); len(taken) != 50 || pending(t, store) != 1 {
		t.Fatalf("taken %d, waiting %d batches", len(taken), pending(t, store))
	}
	wh.setRefuse(takeAll)
	f.drain(context.Background())
	if _, taken := wh.got(); !slices.Equal(taken, want) {
		t.Fatalf("the webhook took %d logs, want each of the 100 once", len(taken))
	}
}

// Thousands of logs wait when the gateway stops: in the buffer, and beside it.
func TestTheStopSpoolsBatchesThatTheWebhookTakes(t *testing.T) {
	store := folderSpool(t)
	wh := newSpoolWebhook(t, http.StatusServiceUnavailable)
	f := NewLogFlusher(wh.URL, spoolTestSecret, time.Hour, 1500)
	f.SetSpool(store, spoolTestKey)
	finalFlushRetryWaitBefore := finalFlushRetryWait
	finalFlushRetryWait = time.Millisecond
	t.Cleanup(func() { finalFlushRetryWait = finalFlushRetryWaitBefore })
	want := logIDs("req", 5500) // 3,000 in the buffer, 2,500 in the spill
	for _, id := range want {
		f.Enqueue(spoolRecord(id))
	}
	f.Close(context.Background())

	batches, err := store.Oldest(context.Background(), 100)
	if err != nil {
		t.Fatal(err)
	}
	spooled := 0
	for _, st := range batches {
		body, err := st.Batch.Body()
		if err != nil {
			t.Fatal(err)
		}
		if len(st.Batch.Entries) > logspool.MaxBatchEntries || len(body) > logspool.MaxBatchBytes+1<<10 {
			t.Errorf("a batch of %d logs and %d bytes", len(st.Batch.Entries), len(body))
		}
		spooled += len(st.Batch.Entries)
	}
	if spooled != len(want) || f.Dropped() != 0 {
		t.Fatalf("spooled %d of %d logs, dropped %d", spooled, len(want), f.Dropped())
	}
}

func TestTheDrainWaitsForTheSeed(t *testing.T) {
	store := folderSpool(t)
	wh := newPickyWebhook(t, takeAll)
	f := NewLogFlusher(wh.URL, spoolTestSecret, 5*time.Millisecond, 100)
	f.SetSpool(store, spoolTestKey)
	seeded := make(chan struct{})
	var drains atomic.Uint64
	f.HoldDrain(seeded, &drains)
	spoolLogs(t, f, "spooled")
	go f.Run(context.Background())
	t.Cleanup(func() { f.Close(context.Background()) })
	f.Enqueue(spoolRecord("new")) // its delivery asks for a drain
	waitUntil(t, "the new log is delivered", func() bool { _, taken := wh.got(); return slices.Contains(taken, "new") })
	time.Sleep(50 * time.Millisecond)
	if _, taken := wh.got(); len(taken) != 1 {
		t.Fatalf("delivered before the seed: %v", taken)
	}
	close(seeded)
	waitUntil(t, "the spooled log is delivered", func() bool { _, taken := wh.got(); return slices.Contains(taken, "spooled") })
	waitUntil(t, "its delivery has a start and an end", func() bool { return drains.Load() == 2 })
}

func waitUntil(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for deadline := time.Now().Add(10 * time.Second); !ok(); time.Sleep(time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("not reached: %s", what)
		}
	}
}

func TestALogThatCannotBeEncodedDoesNotCostTheOthers(t *testing.T) {
	store := folderSpool(t)
	f := spooledFlusher(t, newSpoolWebhook(t, http.StatusUnauthorized).URL, store, 100)
	bad := spoolRecord("bad")
	bad.Timestamp = time.Date(10001, 1, 1, 0, 0, 0, 0, time.UTC) // JSON has no such year
	left, err := f.spoolRecords([]TraceRecord{spoolRecord("req-1"), bad, spoolRecord("req-2")}, nil)
	if err != nil || len(left) != 0 || f.Dropped() != 1 {
		t.Fatalf("%d left, %v, dropped %d", len(left), err, f.Dropped())
	}
	batches, err := store.Oldest(context.Background(), 1)
	if err != nil || len(batches) != 1 || len(batches[0].Batch.Entries) != 2 {
		t.Fatalf("spooled %+v, %v; want the two others", batches, err)
	}
}

// fullDisk is a spool whose disk has no room for now.
type fullDisk struct {
	logspool.Spool
	full bool
}

func (s *fullDisk) Put(ctx context.Context, b *logspool.Batch) (int, int, error) {
	if s.full {
		return 0, 0, errors.New("no space left on device")
	}
	return s.Spool.Put(ctx, b)
}

func TestLogsTheSpoolCannotTakeNowWaitForItsNextWrite(t *testing.T) {
	store := &fullDisk{Spool: folderSpool(t), full: true}
	wh := newSpoolWebhook(t, http.StatusUnauthorized)
	f := spooledFlusher(t, wh.URL, store, 100)
	f.Enqueue(spoolRecord("req-1"))
	f.flush()
	f.flush()
	if f.Dropped() != 0 || pending(t, store) != 0 {
		t.Fatalf("dropped %d, spooled %d batches while the disk is full", f.Dropped(), pending(t, store))
	}
	store.full = false
	f.flush()
	if got := pending(t, store); got != 1 {
		t.Fatalf("spooled batches = %d once there is room, want 1", got)
	}
}
