package logging

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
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

func TestALogTheWebhookCallsMalformedDoesNotHoldTheOthersUp(t *testing.T) {
	path := t.TempDir()
	store := folderSpoolIn(t, path)
	wh := newPickyWebhook(t, refuseLog("bad", http.StatusBadRequest, invalidLogBatch))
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
}

func refuseLog(id string, status int, code string) func([]string, int) (int, string) {
	return func(ids []string, _ int) (int, string) {
		if slices.Contains(ids, id) {
			return status, code
		}
		return 0, ""
	}
}

// later makes the time pass that refused batches wait for their next send.
func later(f *LogFlusher) {
	for id, r := range f.refusals {
		r.at = r.at.Add(-r.wait)
		f.refusals[id] = r
	}
}

// Any other refusal does not say that the log is at fault, so the log is kept.
func TestALogTheWebhookRefusesWaitsAndDoesNotHoldTheOthersUp(t *testing.T) {
	for _, status := range []int{http.StatusBadRequest, http.StatusRequestEntityTooLarge} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			store := folderSpool(t)
			wh := newPickyWebhook(t, refuseLog("bad", status, "invalid"))
			f := spooledFlusher(t, wh.URL, store, 5000)
			good := logIDs("req", 99)
			spoolLogs(t, f, slices.Insert(slices.Clone(good), 40, "bad")...)
			spoolLogs(t, f, "next")
			f.drain(context.Background())
			sends, taken := wh.got()
			if !slices.Equal(taken, append([]string{"next"}, good...)) || pending(t, store) != 1 || f.Dropped() != 0 {
				t.Fatalf("the webhook took %d logs, %d batches wait, %d logs dropped; want the 100 others taken and the one kept",
					len(taken), pending(t, store), f.Dropped())
			}

			f.drain(context.Background())
			if again, _ := wh.got(); again != sends {
				t.Errorf("the refused log was sent again at once")
			}
			var waits []time.Duration
			for range 8 {
				later(f)
				f.drain(context.Background())
				for _, r := range f.refusals {
					waits = append(waits, r.wait)
				}
			}
			if last := waits[len(waits)-1]; last != refusedMaxWait || waits[0] != 2*refusedWait {
				t.Errorf("it waits %v, want longer and longer up to %v", waits, refusedMaxWait)
			}

			wh.setRefuse(takeAll)
			later(f)
			f.drain(context.Background())
			if _, taken := wh.got(); !slices.Contains(taken, "bad") || pending(t, store) != 0 || len(f.refusals) != 0 {
				t.Errorf("not delivered although the webhook takes it now: %d batches wait", pending(t, store))
			}
		})
	}
}

// Many refused logs ahead of the others.
func TestRefusedLogsDoNotUseTheDrainUp(t *testing.T) {
	store := folderSpool(t)
	wh := newPickyWebhook(t, func(ids []string, _ int) (int, string) {
		if slices.ContainsFunc(ids, func(id string) bool { return strings.HasPrefix(id, "bad") }) {
			return http.StatusBadRequest, "invalid"
		}
		return 0, ""
	})
	f := spooledFlusher(t, wh.URL, store, 5000)
	for _, id := range logIDs("bad", 50) {
		spoolLogs(t, f, id)
	}
	good := logIDs("req", 30)
	for _, id := range good {
		spoolLogs(t, f, id)
	}
	for range 20 { // with a call now and then
		f.Enqueue(spoolRecord("new"))
		f.flush()
		f.drain(context.Background())
	}
	_, taken := wh.got()
	taken = slices.DeleteFunc(taken, func(id string) bool { return id == "new" })
	if !slices.Equal(taken, good) || pending(t, store) != 50 {
		t.Fatalf("the webhook took %d of the 30 good logs, %d batches wait", len(taken), pending(t, store))
	}
}

// While a secret is changed, some replicas of the control plane take a batch
// and others refuse the same one.
func TestNoLogIsLostWhileSomeReplicasRefuse(t *testing.T) {
	for name, open := range map[string]func(*testing.T) logspool.Spool{
		"folder": func(t *testing.T) logspool.Spool { return folderSpool(t) },
		"Redis":  func(t *testing.T) logspool.Spool { return spoolForTest(t) },
	} {
		for _, size := range []int{1, 7, 50} {
			t.Run(fmt.Sprintf("%s, batches of %d", name, size), func(t *testing.T) {
				store := open(t)
				random := rand.New(rand.NewPCG(1, uint64(size)))
				wh := newPickyWebhook(t, func([]string, int) (int, string) {
					if random.IntN(2) == 0 {
						return http.StatusBadRequest, "invalid"
					}
					return 0, ""
				})
				f := spooledFlusher(t, wh.URL, store, 5000)
				want := logIDs("req", 40*size)
				for ids := range slices.Chunk(want, size) {
					spoolLogs(t, f, ids...)
				}
				for range 4 {
					f.drain(context.Background())
					later(f)
				}
				wh.setRefuse(takeAll)
				for range 4 {
					later(f)
					f.drain(context.Background())
				}
				if _, taken := wh.got(); !slices.Equal(taken, want) || pending(t, store) != 0 || f.Dropped() != 0 {
					t.Fatalf("the webhook took %d of %d logs, %d batches wait, dropped %d", len(taken), len(want), pending(t, store), f.Dropped())
				}
			})
		}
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
// webhook takes after it does: from then on it is sent less and less often.
func TestARefusedLogAloneWaitsLongerOnceOthersAreTaken(t *testing.T) {
	store := folderSpool(t)
	wh := newPickyWebhook(t, refuseLog("bad", http.StatusBadRequest, ""))
	f := spooledFlusher(t, wh.URL, store, 100)
	f.Enqueue(spoolRecord("bad"))
	f.flush() // refused, and spooled for it
	sends := func() int { n, _ := wh.got(); return n }
	for range 2 {
		before := sends()
		f.drain(context.Background())
		if sends() != before+1 {
			t.Fatal("not sent again although nothing else was taken")
		}
	}
	f.Enqueue(spoolRecord("good"))
	f.flush()
	f.drain(context.Background()) // refused once more
	before := sends()
	f.drain(context.Background())
	if sends() != before {
		t.Error("sent again at once although the webhook takes others")
	}
	if pending(t, store) != 1 || f.Dropped() != 0 {
		t.Fatalf("waiting %d, dropped %d; want the log kept", pending(t, store), f.Dropped())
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

func (s *fullDisk) Put(ctx context.Context, b *logspool.Batch) (logspool.Evicted, error) {
	if s.full {
		return logspool.Evicted{}, errors.New("no space left on device")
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

// The disk is full or read-only, and the webhook is back.
func TestLogsTheSpoolCannotTakeAreSentWithTheNextOnes(t *testing.T) {
	for name, end := range map[string]func(*LogFlusher){
		"at the next flush": (*LogFlusher).flush,
		"at the stop":       func(f *LogFlusher) { f.Close(context.Background()) },
	} {
		t.Run(name, func(t *testing.T) {
			store := &fullDisk{Spool: folderSpool(t), full: true}
			wh := newPickyWebhook(t, func([]string, int) (int, string) { return http.StatusServiceUnavailable, "" })
			f := NewLogFlusher(wh.URL, spoolTestSecret, time.Hour, 100)
			f.SetSpool(store, spoolTestKey)
			f.Enqueue(spoolRecord("req-1"))
			for range maxFlushRetries + 2 {
				f.flush()
			}
			wh.setRefuse(takeAll)
			f.Enqueue(spoolRecord("req-2"))
			end(f)
			if _, taken := wh.got(); !slices.Equal(taken, []string{"req-1", "req-2"}) || f.Dropped() != 0 {
				t.Fatalf("the webhook took %v, dropped %d", taken, f.Dropped())
			}
		})
	}
}

func TestLogsTheWebhookMayHaveAreSentAlone(t *testing.T) {
	folder, ctx := t.TempDir(), context.Background()
	store, root := openFolderSpool(t, folder)
	killed := spooledFlusher(t, "http://127.0.0.1:1", store, 100)
	for _, id := range []string{"oldest", "second", "third"} {
		spoolLogs(t, killed, id)
	}
	root.Close()
	store = folderSpoolIn(t, folder)
	path := t.TempDir()
	want := []string{"oldest"}
	for i := range 2 * unsureBatches {
		want = append(want, fmt.Sprint("recovered-", i))
	}
	for _, id := range want[1:] {
		raw, _ := spoolEntry(spoolRecord(id), nil)
		openJournal(t, path).Add(id, raw)
		if got, err := openJournal(t, path).Recover(ctx, store, spoolTestKey); err != nil || got.Logs != 1 { // a batch each
			t.Fatalf("recovered %+v, %v", got, err)
		}
	}

	wh := newPickyWebhook(t, func([]string, int) (int, string) { return http.StatusServiceUnavailable, "" })
	f := spooledFlusher(t, wh.URL, store, 100)
	if sendUnsure(t, f, store) || uncertain(t, store) != len(want) {
		t.Fatal("the webhook took nothing")
	}
	wh.setRefuse(takeAll)
	for range 2 {
		if !sendUnsure(t, f, store) || uncertain(t, store) != 0 {
			t.Fatal("the webhook took everything it was sent")
		}
		if _, taken := wh.got(); !slices.Equal(taken, want) {
			t.Fatalf("the webhook took %v, want what it may have had and no more: %v", taken, want)
		}
	}
	if got := pending(t, store); got != 2 {
		t.Errorf("%d batches wait, want the second and the third", got)
	}
}

// What the webhook refuses while it takes others, it does not have.
func TestARefusedLogIsNotUncertain(t *testing.T) {
	bothSpools(t, func(t *testing.T, store logspool.Spool) {
		wh := newPickyWebhook(t, func(ids []string, _ int) (int, string) {
			if slices.Contains(ids, "bad") {
				return http.StatusBadRequest, "refused"
			}
			return 0, ""
		})
		f := spooledFlusher(t, wh.URL, store, 100)
		spoolLogs(t, f, "good", "bad")
		// Also when a send before that had no answer.
		batches, err := store.Oldest(context.Background(), 1)
		if err != nil {
			t.Fatal(err)
		}
		lease, err := store.Acquire(context.Background())
		if err != nil || lease == nil {
			t.Fatalf("no lease: %v", err)
		}
		if err := lease.Sending(context.Background(), batches[0].ID); err != nil {
			t.Fatal(err)
		}
		lease.Release(context.Background())
		if uncertain(t, store) != 1 {
			t.Fatal("the batch is not uncertain")
		}
		f.drain(context.Background())
		before, taken := wh.got()
		if !slices.Equal(taken, []string{"good"}) {
			t.Fatalf("the webhook took %v", taken)
		}
		if !sendUnsure(t, f, store) || uncertain(t, store) != 0 {
			t.Error("the refused log counts as uncertain")
		}
		if after, _ := wh.got(); after != before {
			t.Errorf("it was sent %d times more", after-before)
		}
	})
}

// A webhook that refuses every log does not say which ones it has: it does so when
// the gateway has the wrong secret.
func TestARefusalOfAllLogsLeavesThemUncertain(t *testing.T) {
	for _, status := range []int{http.StatusBadRequest, http.StatusRequestEntityTooLarge} {
		bothSpools(t, func(t *testing.T, store logspool.Spool) {
			wh := newPickyWebhook(t, func([]string, int) (int, string) { return status, "" })
			f := spooledFlusher(t, wh.URL, store, 100)
			for i := range drainSkips + 2 {
				spoolLogs(t, f, fmt.Sprint("never sent ", i))
			}
			spoolLogs(t, f, "newest")
			batches, err := store.Oldest(context.Background(), 100)
			if err != nil {
				t.Fatal(err)
			}
			// Batches of the same moment have no order between them.
			newest := batches[slices.IndexFunc(batches, func(st logspool.Stored) bool {
				return st.Batch.Spend[0].RequestID == "newest"
			})].Batch
			lease, err := store.Acquire(context.Background())
			if err != nil || lease == nil {
				t.Fatalf("no lease: %v", err)
			}
			newest.Unsure = true
			if err := lease.Update(context.Background(), newest); err != nil {
				t.Fatal(err)
			}
			lease.Release(context.Background())

			if sendUnsure(t, f, store) || uncertain(t, store) != 1 {
				t.Errorf("%d: %d batches are uncertain, want the one that got no answer", status, uncertain(t, store))
			}
			if sends, _ := wh.got(); sends != drainSkips {
				t.Errorf("%d: %d sends, want %d", status, sends, drainSkips)
			}
			f.drain(context.Background())
			if n := uncertain(t, store); n != 1 {
				t.Errorf("%d: %d batches are uncertain after the others were refused", status, n)
			}
			wh.setRefuse(takeAll)
			if !sendUnsure(t, f, store) || uncertain(t, store) != 0 {
				t.Errorf("%d: the webhook took it", status)
			}
			if _, taken := wh.got(); !slices.Equal(taken, []string{"newest"}) {
				t.Errorf("%d: the webhook took %v", status, taken)
			}
		})
	}
}

// The webhook can have a batch before its answer is there.
func TestABatchOnItsWayIsUncertain(t *testing.T) {
	bothSpools(t, func(t *testing.T, store logspool.Spool) {
		during := 0
		wh := newPickyWebhook(t, func([]string, int) (int, string) { during = uncertain(t, store); return 0, "" })
		f := spooledFlusher(t, wh.URL, store, 100)
		spoolLogs(t, f, "one")
		if n := uncertain(t, store); n != 0 {
			t.Fatalf("%d batches are uncertain that were never sent", n)
		}
		f.drain(context.Background())
		if sends, _ := wh.got(); sends != 1 || during != 1 || uncertain(t, store) != 0 {
			t.Errorf("%d sends, uncertain during it: %d, after it: %d; want 1, 1, 0", sends, during, uncertain(t, store))
		}
	})
}

// The mark is what a gateway knows of a send, also of another one's.
func TestASpooledBatchKeepsThatItsSendGotNoAnswer(t *testing.T) {
	for status, want := range map[int]bool{http.StatusBadGateway: true, http.StatusServiceUnavailable: false} {
		bothSpools(t, func(t *testing.T, store logspool.Spool) {
			wh := newPickyWebhook(t, func([]string, int) (int, string) { return status, "" })
			f := spooledFlusher(t, wh.URL, store, 100)
			spoolLogs(t, f, "one")
			f.drain(context.Background())
			batches, err := store.Oldest(context.Background(), 1)
			if err != nil || len(batches) != 1 || batches[0].Batch == nil {
				t.Fatalf("%+v, %v", batches, err)
			}
			if b := batches[0].Batch; b.Attempts != 1 || b.Unsure != want {
				t.Errorf("after a %d: %d sends, uncertain %v, want 1 and %v", status, b.Attempts, b.Unsure, want)
			}
		})
	}
}

// What is spooled after a send that got no answer may have arrived.
func TestWhichSpooledLogsTheWebhookMayHave(t *testing.T) {
	for name, tc := range map[string]struct {
		answer func(http.ResponseWriter)
		may    bool
	}{
		"no answer":             {func(http.ResponseWriter) { panic(http.ErrAbortHandler) }, true},
		"504 from a proxy":      {func(w http.ResponseWriter) { w.WriteHeader(http.StatusGatewayTimeout) }, true},
		"502 from a proxy":      {func(w http.ResponseWriter) { w.WriteHeader(http.StatusBadGateway) }, true},
		"500":                   {func(w http.ResponseWriter) { w.WriteHeader(http.StatusInternalServerError) }, true},
		"503":                   {func(w http.ResponseWriter) { w.WriteHeader(http.StatusServiceUnavailable) }, false},
		"refused":               {func(w http.ResponseWriter) { w.WriteHeader(http.StatusBadRequest) }, false},
		"nobody at the address": {nil, false},
	} {
		t.Run(name, func(t *testing.T) {
			url := "http://127.0.0.1:1"
			if tc.answer != nil {
				srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { tc.answer(w) }))
				t.Cleanup(srv.Close)
				url = srv.URL
			}
			for _, late := range []bool{false, true} { // the late cost of a request
				bothSpools(t, func(t *testing.T, store logspool.Spool) {
					f := spooledFlusher(t, url, store, 100)
					spoolLogs(t, f, "never sent")
					sent := spoolRecord("sent")
					sent.SettlesRequest = late
					f.Enqueue(sent)
					for range maxFlushRetries + 1 {
						f.flush()
					}
					if n := pending(t, store); n != 2 {
						t.Fatalf("%d batches wait", n)
					}
					if may := uncertain(t, store) == 1; may != tc.may {
						t.Errorf("late cost %v: the webhook may have it: %v, want %v", late, may, tc.may)
					}
				})
			}
		})
	}
}

// Close's time runs out while a flush sends its batches, which the webhook has by
// then. All of them wait in the spool after it, and the logs that came later too.
func TestAStopThatCutsAFlushOffKnowsWhatTheWebhookMayHave(t *testing.T) {
	bothSpools(t, func(t *testing.T, store logspool.Spool) {
		var sends atomic.Int32
		srv := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			sends.Add(1)
			<-r.Context().Done()
		}))
		t.Cleanup(srv.Close)
		f := spooledFlusher(t, srv.URL, store, 5000)
		for _, id := range logIDs("sent", 2500) {
			f.Enqueue(spoolRecord(id))
		}
		done := make(chan struct{})
		go func() { f.flush(); close(done) }()
		waitUntil(t, "the webhook has the flush", func() bool { return sends.Load() == 3 })
		for _, id := range logIDs("later", 1000) {
			f.Enqueue(spoolRecord(id))
		}
		ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
		defer cancel()
		f.Close(ctx)
		<-done
		if n, may := pending(t, store), uncertain(t, store); n != 4 || may != 3 {
			t.Errorf("%d batches wait, and the webhook may have %d of them, want 4 and 3", n, may)
		}
	})
}

// The last sends of a stop are sends like the others.
func TestWhichLogsOfAStopTheWebhookMayHave(t *testing.T) {
	prevAttempts, prevWait := finalFlushAttempts, finalFlushRetryWait
	finalFlushAttempts, finalFlushRetryWait = 2, time.Millisecond
	t.Cleanup(func() { finalFlushAttempts, finalFlushRetryWait = prevAttempts, prevWait })
	for name, tc := range map[string]struct {
		answer http.HandlerFunc
		may    int
	}{
		"answers too late": {func(_ http.ResponseWriter, r *http.Request) { <-r.Context().Done() }, 1},
		"no answer":        {func(http.ResponseWriter, *http.Request) { panic(http.ErrAbortHandler) }, 1},
		"500":              {func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusInternalServerError) }, 1},
		"503":              {func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusServiceUnavailable) }, 0},
	} {
		t.Run(name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				tc.answer(w, r)
			}))
			t.Cleanup(srv.Close)
			bothSpools(t, func(t *testing.T, store logspool.Spool) {
				f := spooledFlusher(t, srv.URL, store, 100)
				f.Enqueue(spoolRecord("one"))
				ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
				defer cancel()
				f.Close(ctx)
				if n, may := pending(t, store), uncertain(t, store); n != 1 || may != tc.may {
					t.Errorf("%d batches wait, and the webhook may have %d of them, want 1 and %d", n, may, tc.may)
				}
			})
		})
	}
}

// What the webhook may have is known for each log. One flush that it takes says
// nothing of a log that waited meanwhile, and that log nothing of the others.
func TestALogStaysUncertainUntilItIsSent(t *testing.T) {
	bothSpools(t, func(t *testing.T, store logspool.Spool) {
		wh := newSpoolWebhook(t, http.StatusBadGateway)
		f := spooledFlusher(t, wh.URL, store, 100)
		f.Enqueue(spoolRecord("may be there"))
		f.flush()
		waits := f.take()
		wh.set(http.StatusOK, "")
		f.Enqueue(spoolRecord("taken"))
		f.flush()
		spoolLogs(t, f, "never sent")
		if n := uncertain(t, store); n != 0 {
			t.Fatalf("%d batches are uncertain that were never sent", n)
		}
		if left, err := f.spoolRecords(waits, nil); err != nil || len(left) != 0 || uncertain(t, store) != 1 {
			t.Errorf("%d logs left (%v), %d batches uncertain; want the one whose send got no answer", len(left), err, uncertain(t, store))
		}
		if len(f.unanswered) != 0 {
			t.Errorf("%d logs are remembered that are no longer here", len(f.unanswered))
		}
	})
}

// askedSpool counts how often it was asked for all batches that are in doubt.
type askedSpool struct {
	logspool.Spool
	times int
}

func (s *askedSpool) Unsure(ctx context.Context) ([]string, error) {
	s.times++
	return s.Spool.Unsure(ctx)
}

// After an update every batch of the older gateway is in doubt, and there can be
// thousands. They are named once, not again for every few that are sent.
func TestManyLogsInDoubtAreNamedOnce(t *testing.T) {
	bothSpools(t, func(t *testing.T, store logspool.Spool) {
		wh := newPickyWebhook(t, takeAll)
		asked := &askedSpool{Spool: store}
		f := spooledFlusher(t, wh.URL, asked, 100)
		want := logIDs("waits", 10*unsureBatches+1)
		for _, id := range want {
			raw, _ := spoolEntry(spoolRecord(id), nil)
			if err := f.spoolBatch([]json.RawMessage{raw}, nil, true); err != nil {
				t.Fatal(err)
			}
		}
		if !sendUnsure(t, f, asked) || uncertain(t, store) != 0 {
			t.Error("the webhook took everything it was sent, and logs are in doubt")
		}
		if _, taken := wh.got(); !slices.Equal(taken, want) {
			t.Errorf("the webhook took %v, want %v", taken, want)
		}
		if asked.times != 2 {
			t.Errorf("asked %d times which are in doubt, want before the first and after the last", asked.times)
		}
	})
}
