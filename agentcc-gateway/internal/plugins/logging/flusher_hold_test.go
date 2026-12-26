package logging

import (
	"context"
	"net/http"
	"slices"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// Records are held in memory for longer than a flush interval only when each has a
// copy on the disk: a killed gateway loses the others.
func TestRecordsWithoutACopyAreHeldForAFlushIntervalAtMost(t *testing.T) {
	folder := func(t *testing.T, maxBytes int64) *logspool.Journal {
		t.Helper()
		journal, err := logspool.OpenJournal(statedir.Share{Path: t.TempDir(), MaxBytes: maxBytes})
		if err != nil {
			t.Fatal(err)
		}
		return journal
	}
	for name, tc := range map[string]struct {
		journal func(t *testing.T) *logspool.Journal
		held    bool
	}{
		"with a copy":        {func(t *testing.T) *logspool.Journal { return folder(t, 1<<20) }, true},
		"no folder":          {func(t *testing.T) *logspool.Journal { return nil }, false},
		"the folder is full": {func(t *testing.T) *logspool.Journal { return folder(t, 10) }, false},
	} {
		t.Run(name, func(t *testing.T) {
			wh := newSpoolWebhook(t, http.StatusOK)
			f := NewLogFlusher(wh.URL, spoolTestSecret, 300*time.Millisecond, 100)
			f.SetJournal(tc.journal(t))
			ctx, stop := context.WithCancel(context.Background())
			defer stop()
			go f.Run(ctx)

			release := f.HoldNew(func() {})
			f.Enqueue(spoolRecord("req-1"))
			f.Flush()
			if got := wh.requestIDs(); len(got) > 0 {
				t.Fatalf("%v was sent at once", got)
			}
			time.Sleep(1200 * time.Millisecond)
			if got := len(wh.requestIDs()) == 0; got != tc.held {
				t.Errorf("held for four intervals: %v, want %v", got, tc.held)
			}
			if got := release(); got != tc.held {
				t.Errorf("release says that all were held: %v, want %v", got, tc.held)
			}
			for end := time.Now().Add(5 * time.Second); !slices.Equal(wh.requestIDs(), []string{"req-1"}); time.Sleep(5 * time.Millisecond) {
				if time.Now().After(end) {
					t.Fatalf("the webhook got %v, want the record once", wh.requestIDs())
				}
			}
		})
	}
}

// The flushes come at their own times: the next one can be almost an interval after
// the hold was old enough.
func TestAFlushComesWhenAHoldIsAsOldAsTheInterval(t *testing.T) {
	f := NewLogFlusher(newSpoolWebhook(t, http.StatusOK).URL, spoolTestSecret, 50*time.Millisecond, 100)
	defer f.HoldNew(func() {})()
	f.Enqueue(spoolRecord("req-1"))
	select {
	case <-f.kick:
	case <-time.After(5 * time.Second):
		t.Fatal("no flush was asked for")
	}
	f.Flush()
	if f.later != nil || len(f.buffer) > 0 {
		t.Error("the record is still held")
	}
}

// Whose records are lost, in each way that one can be.
func TestLostRecordsAreCountedByOrganization(t *testing.T) {
	of := func(id, org string) TraceRecord {
		rec := spoolRecord(id)
		rec.Metadata = map[string]string{"cost": "1", "key_org_id": org}
		return rec
	}
	want := func(t *testing.T, f *LogFlusher, a, b, dropped int64) {
		t.Helper()
		if lost := f.Lost(); lost.Of("org-a") != a || lost.Of("org-b") != b || f.Dropped() != dropped {
			t.Errorf("lost %d of org-a and %d of org-b, %d in all; want %d, %d and %d", lost.Of("org-a"), lost.Of("org-b"), f.Dropped(), a, b, dropped)
		}
	}
	t.Run("the buffer is full", func(t *testing.T) {
		f := NewLogFlusher(newSpoolWebhook(t, http.StatusOK).URL, spoolTestSecret, time.Hour, 1) // holds 2
		for _, org := range []string{"org-a", "org-a", "org-b"} {
			f.Enqueue(of("req-"+org, org))
		}
		want(t, f, 0, 1, 1)
	})
	t.Run("the webhook calls it malformed", func(t *testing.T) {
		wh := newSpoolWebhook(t, http.StatusBadRequest)
		wh.set(http.StatusBadRequest, "invalid_log_batch")
		f := spooledFlusher(t, wh.URL, folderSpool(t), 100)
		f.Enqueue(of("req-1", "org-b"))
		f.flush()
		want(t, f, 0, 1, 1)
	})
	t.Run("the webhook refuses it and there is no spool", func(t *testing.T) {
		f := NewLogFlusher(newSpoolWebhook(t, http.StatusBadRequest).URL, spoolTestSecret, time.Hour, 100)
		f.Enqueue(of("req-1", "org-b"))
		f.flush()
		want(t, f, 0, 1, 1)
	})
	t.Run("the spool is full", func(t *testing.T) {
		wh := newSpoolWebhook(t, http.StatusUnauthorized)
		root, err := statedir.Open(t.TempDir(), 1<<20)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { root.Close() })
		dir, err := root.Dir("logs", 1)
		if err != nil {
			t.Fatal(err)
		}
		refused, err := root.Dir("logs-refused", 1)
		if err != nil {
			t.Fatal(err)
		}
		f := spooledFlusher(t, wh.URL, logspool.NewDirStore(dir, refused, "monthly"), 100)
		f.Enqueue(of("req-first", "org-b"))
		f.flush()
		for i := 0; f.Dropped() == 0 && i < 200; i++ {
			f.Enqueue(of("req-"+time.Now().String(), "org-a"))
			f.flush()
		}
		want(t, f, f.Dropped()-1, 1, max(1, f.Dropped())) // what is kept of the first one's spend takes room too
	})
	t.Run("a waiting batch is damaged", func(t *testing.T) {
		store := folderSpool(t)
		other, _, err := logspool.NewBatch([]byte("another key"), time.Now(), nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := store.Put(context.Background(), other); err != nil {
			t.Fatal(err)
		}
		f := spooledFlusher(t, newSpoolWebhook(t, http.StatusOK).URL, store, 100)
		f.drain(context.Background())
		want(t, f, 1, 1, 0) // it can be anybody's
	})
}
