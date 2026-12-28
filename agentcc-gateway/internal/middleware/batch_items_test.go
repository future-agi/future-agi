package middleware

import (
	"bytes"
	"context"
	"log/slog"
	"math"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

const mibOfResults = 1 << 20

// roomsForItems is a budget where results may take most, and whole for one batch alone, and
// n open batches of it. All numbers are MiB.
func roomsForItems(most, whole int64, n int) (*BodyBudget, []*BatchRoom) {
	b := NewBodyBudget(1<<40, 0, 0, 0)
	b.ResultsMayUse(0, 0, most*mibOfResults, whole*mibOfResults)
	rooms := make([]*BatchRoom, n)
	for i := range rooms {
		rooms[i] = openBatchOf(b, "one", new([]string))
	}
	return b, rooms
}

// startItemsOf asks for n items of room. ok and full count the answers.
func startItemsOf(ctx context.Context, room *BatchRoom, n int) (ok, full *atomic.Int64) {
	ok, full = new(atomic.Int64), new(atomic.Int64)
	for range n {
		go func() {
			switch started, noRoom := room.Start(ctx, nil); {
			case started:
				ok.Add(1)
			case noRoom:
				full.Add(1)
			}
		}()
	}
	synctest.Wait()
	return ok, full
}

// Items that run count: 1 MiB each before the first result of their batch, and then the
// mean of its results. A result lets others start in the same moment.
func TestRunningItemsCountForTheirResults(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		b, rooms := roomsForItems(40, 40, 2)
		later := rooms[1]
		ctx, cancel := context.WithCancel(t.Context())
		defer synctest.Wait()
		defer cancel()
		at := time.Now()
		ok, _ := startItemsOf(ctx, later, 30)
		if n := ok.Load(); n != 21 { // until they are over half
			t.Fatalf("%d items of a later batch started, want 21", n)
		}
		if n := b.tracker.kept.running; n != 21*mibOfResults {
			t.Fatalf("they count for %d, want 1 MiB each", n)
		}
		later.Ended(mibOfResults / 2)
		synctest.Wait()
		if n := ok.Load(); n != 30 || time.Since(at) > 0 {
			t.Errorf("%d items started after %s, want all 30 at once: results are half as large", n, time.Since(at))
		}
		if n := b.tracker.kept.running; n != 29*mibOfResults/2 {
			t.Errorf("29 items count for %d, want half a MiB each", n)
		}
		for range 29 {
			later.Ended(0)
		}
		if n := b.tracker.kept.running; n != 0 || b.tracker.kept.all != mibOfResults/2 {
			t.Errorf("%d for running items and %d for results at the end", n, b.tracker.kept.all)
		}
	})
}

// Batches that start together get their items in turn, so each one soon knows how large its
// results are. A slow first item holds only its own batch.
func TestASlowFirstItemHoldsOnlyItsBatch(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		_, rooms := roomsForItems(200, 200, 30) // 100 items without a known size
		ctx, cancel := context.WithCancel(t.Context())
		defer synctest.Wait()
		defer cancel()
		const slow, items = 7, 100
		start := time.Now()
		var ended atomic.Int64
		var last atomic.Int64
		for i, room := range rooms {
			for range 10 {
				go func() {
					for range items / 10 {
						ok, _ := room.Start(ctx, nil)
						if !ok {
							return
						}
						d := 10 * time.Millisecond
						if i == slow {
							d = time.Minute
						}
						time.Sleep(d)
						room.Ended(20 << 10)
						if i != slow {
							ended.Add(1)
							last.Store(int64(time.Since(start)))
						}
					}
				}()
			}
		}
		time.Sleep(time.Hour)
		if n := ended.Load(); n != 29*items {
			t.Fatalf("%d items ended, want %d", n, 29*items)
		}
		if d := time.Duration(last.Load()); d > 150*time.Millisecond {
			t.Errorf("the other batches took %s, want about 100ms", d)
		}
	})
}

// The oldest batch goes on past the room while no batch has ended, up to the most of one
// batch alone. What is left then gets no memory, once nothing runs that could need less.
func TestOneBatchStopsAtTheMostOfTheGateway(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		var log bytes.Buffer
		defer slog.SetDefault(slog.Default())
		slog.SetDefault(slog.New(slog.NewTextHandler(&log, nil)))
		b, rooms := roomsForItems(40, 100, 1)
		ctx, cancel := context.WithCancel(t.Context())
		defer synctest.Wait()
		defer cancel()
		ok, full := startItemsOf(ctx, rooms[0], 130)
		const atOnce = 41 // the room of 40, and one
		if n := ok.Load(); n != atOnce {
			t.Fatalf("%d items started at once, want %d", n, atOnce)
		}
		for ended := range int64(100) {
			// Past the room, each item that runs needs three times its result.
			running := ok.Load() - ended
			if ok.Load() > atOnce && ended+3*(running-1)+1 > 100 {
				t.Fatalf("%d items run beside %d results", running, ended)
			}
			if full.Load() != 0 {
				t.Fatalf("%d items got no memory while %d run", full.Load(), running)
			}
			rooms[0].Ended(mibOfResults)
			synctest.Wait()
		}
		if ok.Load() != 100 || full.Load() != 30 {
			t.Errorf("%d items started and %d got no memory, want 100 and 30", ok.Load(), full.Load())
		}
		if n := b.tracker.kept.all; n != 100*mibOfResults {
			t.Errorf("%d bytes of results, want 100 MiB", n)
		}
		if n := strings.Count(log.String(), "the results of one batch fill the memory"); n != 1 {
			t.Errorf("%d lines say that the batch filled the memory, want 1", n)
		}
	})
}

// A batch waits, and gets no error, while results of ended batches hold memory.
func TestABatchWaitsForResultsThatCanGo(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		_, rooms := roomsForItems(40, 100, 2)
		rooms[0].Keep(39 * mibOfResults)
		rooms[0].GiveBack()
		rooms[1].Keep(20 * mibOfResults)
		ok, full := startItemsOf(t.Context(), rooms[1], 3)
		time.Sleep(time.Hour)
		if ok.Load() != 0 || full.Load() != 0 {
			t.Fatalf("%d items started and %d got no memory, want all to wait", ok.Load(), full.Load())
		}
		rooms[0].Forget()
		synctest.Wait()
		if ok.Load() != 3 {
			t.Errorf("%d items started when the results were gone, want 3", ok.Load())
		}
	})
}

// An item that waited for its turn is asked again: results came that were larger.
func TestAnItemIsAskedAgainBeforeItRuns(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		b, rooms := roomsForItems(40, 100, 2)
		later := rooms[1]
		if ok, _ := startItemsOf(t.Context(), later, 2); ok.Load() != 2 {
			t.Fatal("the items did not start")
		}
		if !later.StillFits() {
			t.Error("nothing changed, and the item does not fit")
		}
		later.Keep(21 * mibOfResults)
		if later.StillFits() {
			t.Error("the item fits with more than half in use")
		}
		if n := b.tracker.kept.running; n != mibOfResults {
			t.Errorf("one item runs and counts for %d", n)
		}
	})
}

func TestAnItemThatStopsWaitingCountsForNothing(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		b, rooms := roomsForItems(40, 100, 2)
		rooms[1].Keep(30 * mibOfResults)
		ctx, cancel := context.WithCancel(t.Context())
		ok, full := startItemsOf(ctx, rooms[1], 5)
		cancel()
		synctest.Wait()
		rooms[1].Forget()
		if ok.Load()+full.Load() != 0 || len(rooms[1].waiting) != 0 || b.tracker.kept.running != 0 {
			t.Errorf("%d started, %d got no memory, %d wait, %d counted", ok.Load(), full.Load(), len(rooms[1].waiting), b.tracker.kept.running)
		}
	})
}

// An item of a cancelled batch ends as cancelled, not for want of memory.
func TestAnItemOfACancelledBatchDoesNotAskForMemory(t *testing.T) {
	b, rooms := roomsForItems(40, 100, 1)
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	for _, held := range []int64{0, 100 * mibOfResults} {
		rooms[0].Keep(held)
		if ok, full := rooms[0].Start(ctx, nil); ok || full || b.tracker.kept.running != 0 {
			t.Errorf("with %d MiB of results: started %v, no memory %v, %d counted", held/mibOfResults, ok, full, b.tracker.kept.running)
		}
	}
}

// Without a memory limit nothing waits and nothing ends.
func TestItemsStartWithoutAMemoryLimit(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		b := NewBodyBudget(1<<20, 0, 0, 0)
		b.ResultsMayUse(0, 0, 0, 0)
		open := openBatchOf(b, "one", new([]string))
		later := openBatchOf(b, "one", new([]string))
		open.Keep(math.MaxInt64 / 4)
		if ok, _ := startItemsOf(t.Context(), later, 1000); ok.Load() != 1000 {
			t.Errorf("%d of 1000 items started", ok.Load())
		}
	})
}

// A loan leaves the running items the memory of their results, and hears when they need less.
func TestALoanLeavesRunningItemsTheirMemory(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const mib = 1 << 20
		b := NewBodyBudget(100*mib, 0, 0, 0)
		b.ResultsMayUse(0, 0, 1<<40, 1<<40)
		loan, room := b.Loan(1<<40, 7), openBatchOf(b, "one", new([]string))
		var told atomic.Int32
		loan.Notify(func() { told.Add(1) })
		if ok, _ := startItemsOf(t.Context(), room, 40*plannedPerByte); ok.Load() != 40*plannedPerByte {
			t.Fatal("the items did not start")
		}
		if loan.Lend(70 * mib * plannedPerByte) {
			t.Fatal("it lends what the running items will need")
		}
		if loan.Wanted() {
			t.Error("the budget wants a loan back for results that are not there")
		}
		told.Store(0)
		room.Ended(1 << 10)
		synctest.Wait()
		if told.Load() == 0 || !loan.Lend(70*mib*plannedPerByte) {
			t.Error("the results are small, and nobody heard that there is room")
		}
	})
}

// The oldest batch runs many slow items. A later one still runs its own, one at a time.
func TestABatchStartsBesideTheSlowItemsOfTheOldest(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		_, rooms := roomsForItems(200, 200, 2)
		if ok, _ := startItemsOf(t.Context(), rooms[0], 101); ok.Load() != 101 { // over half
			t.Fatalf("%d items of the oldest batch started, want 101", ok.Load())
		}
		ctx, cancel := context.WithTimeout(t.Context(), time.Minute)
		defer cancel()
		start, later := time.Now(), rooms[1]
		for i := range 3 {
			if ok, _ := later.Start(ctx, nil); !ok || time.Since(start) > 0 {
				t.Fatalf("item %d of the later batch: started %v after %s", i, ok, time.Since(start))
			}
			later.Ended(20 << 10)
		}
	})
}

// The last item of another batch ends. Until that batch has ended too, the memory that it
// will leave is not counted, and the items of the oldest wait for it.
func TestTheOldestWaitsForABatchThatIsAboutToEnd(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		_, rooms := roomsForItems(40, 60, 2)
		oldest, other := rooms[0], rooms[1]
		if ok, _ := startItemsOf(t.Context(), other, 1); ok.Load() != 1 {
			t.Fatal("the item of the other batch did not start")
		}
		oldest.Keep(40 * mibOfResults)
		ok, full := startItemsOf(t.Context(), oldest, 20)
		started := ok.Load()
		for range started {
			oldest.Ended(1 * mibOfResults)
		}
		other.Ended(30 * mibOfResults)
		synctest.Wait()
		if full.Load() != 0 {
			t.Fatalf("%d items got no memory before the other batch had ended", full.Load())
		}
		other.GiveBack()
		other.Forget()
		synctest.Wait()
		if ok.Load() == started || full.Load() != 0 {
			t.Errorf("%d items started before and %d after the other batch left, %d got no memory", started, ok.Load(), full.Load())
		}
	})
}

// Two batches wait, nothing runs and nothing has ended: the oldest gets the final error, and
// the other one goes on once the oldest has left.
func TestTheOldestOfTwoWaitingBatchesEnds(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		_, rooms := roomsForItems(40, 60, 2)
		oldest, other := rooms[0], rooms[1]
		oldest.Keep(60 * mibOfResults)
		ctx, cancel := context.WithTimeout(t.Context(), time.Minute)
		defer cancel()
		otherOK, otherFull := startItemsOf(ctx, other, 3)
		ok, full := startItemsOf(ctx, oldest, 3)
		if ok.Load() != 0 || full.Load() != 3 {
			t.Fatalf("%d items of the oldest started and %d got no memory, want 0 and 3", ok.Load(), full.Load())
		}
		if otherOK.Load() != 0 || otherFull.Load() != 0 {
			t.Fatalf("%d items of the other batch started and %d got no memory, want both to wait", otherOK.Load(), otherFull.Load())
		}
		oldest.GiveBack()
		oldest.Forget()
		synctest.Wait()
		if otherOK.Load() != 3 {
			t.Errorf("%d items of the other batch started once the oldest had left, want 3", otherOK.Load())
		}
	})
}
