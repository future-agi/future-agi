package room

import (
	"context"
	"fmt"
	"math/rand/v2"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

const mib = 1 << 20

func emptyTexts(t *testing.T, r *Texts) {
	t.Helper()
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.used != 0 || len(r.held) != 0 || len(r.line) != 0 || len(r.picked) != 0 {
		t.Errorf("after all texts: used %d, held %v, %d wait, %d picked", r.used, r.held, len(r.line), len(r.picked))
	}
}

// load is what answers do: they arrive over a line that all share, wait for a CPU with
// the whole text, and leave the room for texts when they have it.
type load struct {
	callers    []string
	size, most int64
	known      bool // the size is known before the text arrives
	cpus       int
}

// run returns when each answer was done.
func (l load) run(t *testing.T, r *Texts) (last time.Duration, slowest map[string]time.Duration) {
	t.Helper()
	const line, work = 200 * mib, 15 * mib // a second
	start := time.Now()
	wire, cpus := make(chan struct{}, 1), make(chan struct{}, l.cpus)
	type end struct {
		caller string
		at     time.Duration
	}
	ends := make(chan end)
	for _, caller := range l.callers {
		go func() {
			var text *Text
			most := l.most
			if l.known {
				most = l.size
			}
			if r != nil {
				text = r.Text(caller, most)
				defer text.Close()
			}
			take := func(n int64) {
				if text == nil {
					return
				}
				if _, err := text.Take(t.Context(), n); err != nil {
					t.Error(err)
				}
				r.mu.Lock()
				defer r.mu.Unlock()
				if r.used > r.limit && r.used != text.held {
					t.Errorf("the texts hold %d of %d MiB", r.used/mib, r.limit/mib)
				}
			}
			if l.known {
				take(l.size)
			}
			for got := int64(0); got < l.size; got += mib {
				if !l.known {
					take(mib)
				}
				wire <- struct{}{}
				time.Sleep(time.Second * mib / line)
				<-wire
			}
			if text != nil {
				text.Arrived(l.size)
			}
			cpus <- struct{}{}
			if text != nil {
				text.Close()
			}
			time.Sleep(time.Duration(l.size) * time.Second / work)
			<-cpus
			ends <- end{caller, time.Since(start)}
		}()
	}
	slowest = make(map[string]time.Duration)
	for range l.callers {
		e := <-ends
		last, slowest[e.caller] = max(last, e.at), max(slowest[e.caller], e.at)
	}
	return last, slowest
}

func callers(n int, name string) (all []string) {
	for range n {
		all = append(all, name)
	}
	return all
}

// The room must not slow down what the CPU limits.
func TestTheCPUAlwaysHasATextToWorkOn(t *testing.T) {
	for _, limit := range []int64{30 * mib, 170 * mib} {
		for _, size := range []int64{2 * mib, 6 * mib, 9 * mib} {
			for _, known := range []bool{false, true} {
				cpus := 1
				if limit > 30*mib {
					cpus = 2
				}
				t.Run(fmt.Sprintf("room %d, %d MiB, known %t", limit/mib, size/mib, known), func(t *testing.T) {
					synctest.Test(t, func(t *testing.T) {
						l := load{callers: callers(200, "a"), size: size, most: 10 * mib, known: known, cpus: cpus}
						free, _ := l.run(t, nil)
						r := NewTexts(limit, 10*mib)
						with, _ := l.run(t, r)
						t.Logf("without a room %v, with it %v", free, with)
						if with > free*105/100 {
							t.Errorf("the room makes 200 answers %v long, without it %v", with, free)
						}
						emptyTexts(t, r)
					})
				})
			}
		}
	}
}

func TestOneCallerDoesNotKeepAnotherWaiting(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := NewTexts(30*mib, 10*mib)
		// The answers of one caller stop in the middle, as many as get room.
		ctx, cancel := context.WithCancel(t.Context())
		for range 40 {
			go func() {
				s := r.Text("slow", 10*mib)
				defer s.Close()
				for range 3 {
					if _, err := s.Take(ctx, mib); err != nil {
						return
					}
				}
				<-ctx.Done()
			}()
		}
		synctest.Wait()
		for i := range 20 {
			other := r.Text("other", 10*mib)
			for range 10 {
				if waited, err := other.Take(t.Context(), mib); err != nil || waited {
					t.Fatalf("answer %d of the other caller: waited %t, %v", i, waited, err)
				}
			}
			other.Close()
		}
		cancel()
		synctest.Wait()
		emptyTexts(t, r)
	})
}

// 200 large answers of one caller hold the room and want more of it. The small ones of
// another caller, some at once, do not wait for them.
func TestSmallTextsOfAnotherCallerDoNotWaitForManyLargeOnes(t *testing.T) {
	for _, limit := range []int64{30 * mib, 170 * mib} {
		for _, size := range []int64{200 << 10, mib} {
			for _, atOnce := range []int{1, 5, 20} {
				t.Run(fmt.Sprintf("room %d, %d KiB, %d at once", limit/mib, size>>10, atOnce), func(t *testing.T) {
					t.Parallel()
					synctest.Test(t, func(t *testing.T) {
						r := NewTexts(limit, 10*mib)
						ended := make(chan struct{})
						go func() {
							load{callers: callers(200, "a"), size: 9 * mib, most: 10 * mib, cpus: 1}.run(t, r)
							close(ended)
						}()
						time.Sleep(5 * time.Second)
						var mu sync.Mutex
						var longest time.Duration
						n := 0
						for running := true; running; {
							for range atOnce {
								go func() {
									start := time.Now()
									s := r.Text("b", 10*mib)
									defer s.Close()
									if _, err := s.Take(t.Context(), size); err != nil {
										t.Error(err)
									}
									mu.Lock()
									longest, n = max(longest, time.Since(start)), n+1
									mu.Unlock()
									time.Sleep(20 * time.Millisecond)
								}()
							}
							select {
							case <-ended:
								running = false
							case <-time.After(time.Second):
							}
						}
						synctest.Wait()
						time.Sleep(time.Minute)
						t.Logf("%d small ones, the longest wait is %v", n, longest)
						if longest > 500*time.Millisecond {
							t.Errorf("a small answer of another caller waited %v", longest)
						}
						emptyTexts(t, r)
					})
				})
			}
		}
	}
}

// steady lets n calls of each caller take a small text again and again, until stop.
func steady(t *testing.T, r *Texts, n int, size int64, callers ...string) (stop func()) {
	ended := make(chan struct{})
	for i := range n * len(callers) {
		go func() {
			time.Sleep(time.Duration(i) * time.Millisecond) // so that they overlap
			for {
				select {
				case <-ended:
					return
				default:
				}
				s := r.Text(callers[i%len(callers)], 10*mib)
				if _, err := s.Take(t.Context(), size); err != nil {
					t.Error(err)
				}
				time.Sleep(20 * time.Millisecond)
				s.Close()
			}
		}()
	}
	time.Sleep(time.Second)
	return func() { close(ended); time.Sleep(time.Minute) }
}

// Small texts that come all the time do not keep a large one waiting for ever, also
// not one that needs the whole room and more.
func TestSmallTextsDoNotStarveALargeOne(t *testing.T) {
	for _, size := range []int64{9 * mib, 25 * mib, 50 * mib} {
		for _, known := range []bool{false, true} {
			for _, small := range [][]string{{"other"}, {"own"}, {"other", "own", "third"}} {
				t.Run(fmt.Sprintf("%d MiB, known %t, beside %v", size/mib, known, small), func(t *testing.T) {
					synctest.Test(t, func(t *testing.T) {
						r := NewTexts(30*mib, 10*mib)
						stop := steady(t, r, 60, 200<<10, small...)
						ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
						defer cancel()
						start := time.Now()
						large, step := r.Text("own", max(size, 10*mib)), int64(mib)
						if known {
							large, step = r.Text("own", size), size
						}
						for got := int64(0); got < size; got += step {
							if _, err := large.Take(ctx, step); err != nil {
								t.Errorf("after %d MiB: %v", got/mib, err)
								break
							}
						}
						t.Logf("the large one has its room after %v", time.Since(start))
						large.Close()
						stop()
						emptyTexts(t, r)
					})
				})
			}
		}
	}
}

// Whatever the texts are, all of them arrive, and they never hold more than the room
// and what one can need more than usual. A deadlock ends the test.
func TestEveryTextArrives(t *testing.T) {
	for seed := range uint64(400) {
		synctest.Test(t, func(t *testing.T) {
			rnd := rand.New(rand.NewPCG(seed, 1))
			pick := func(of ...int64) int64 { return of[rnd.IntN(len(of))] }
			r := NewTexts(pick(30, 40, 170)*mib, 10*mib)
			names, largest := int(pick(1, 2, 3, 10)), pick(10, 10, 50)*mib
			var all sync.WaitGroup
			for range pick(5, 40, 200) {
				caller, size := fmt.Sprint(rnd.IntN(names)), min(pick(100<<10, mib, 3*mib, 9*mib, 50*mib), largest)
				known, leaves := rnd.IntN(3) == 0, rnd.IntN(5) == 0
				begin, piece, work := time.Duration(rnd.IntN(1000)), time.Duration(rnd.IntN(20)), time.Duration(rnd.IntN(300))
				step := pick(64<<10, mib, 4*mib)
				all.Go(func() {
					time.Sleep(begin * time.Millisecond)
					most := largest
					if known {
						most, step = size, size
					}
					s := r.Text(caller, most)
					defer s.Close()
					ctx := t.Context()
					if leaves {
						c, cancel := context.WithTimeout(ctx, work*time.Millisecond)
						defer cancel()
						ctx = c
					}
					for got := int64(0); got < size; got += step {
						if _, err := s.Take(ctx, step); err != nil {
							if !leaves {
								t.Error(err)
							}
							return
						}
						r.mu.Lock()
						if r.used > r.limit+largest-10*mib {
							t.Errorf("seed %d: the texts hold %d of %d MiB", seed, r.used/mib, r.limit/mib)
						}
						r.mu.Unlock()
						time.Sleep(piece * time.Millisecond)
					}
					s.Arrived(size)
					time.Sleep(work * time.Millisecond)
				})
			}
			all.Wait()
			emptyTexts(t, r)
		})
	}
}

// An ordinary step leaves enough for one more text.
func TestAnOrdinaryStepLeavesRoomForOneMoreText(t *testing.T) {
	for seed := range uint64(1000) {
		synctest.Test(t, func(t *testing.T) {
			rnd := rand.New(rand.NewPCG(seed, 1))
			r, work := NewTexts(40*mib, 10*mib), New(80*mib, 0).KeepLast(10*mib)
			ctx, cancel := context.WithCancel(t.Context())
			var all sync.WaitGroup
			for i := range 10 {
				begin, piece := time.Duration(rnd.IntN(1000)), time.Duration(rnd.IntN(100))
				all.Go(func() {
					time.Sleep(begin * time.Millisecond)
					caller := fmt.Sprint(i % 2)
					s, share := r.Text(caller, 10*mib), work.Share(caller)
					defer share.Close()
					defer s.Close()
					for range 10 {
						if _, err := s.Take(ctx, mib); err != nil {
							return
						}
						time.Sleep(piece * time.Millisecond)
					}
					s.Arrived(9 * mib)
					if !share.Grow(45*mib) && share.Wait(ctx, 45*mib) != nil {
						return
					}
					s.Close()
					share.Keep(18 * mib)
					<-ctx.Done()
				})
			}
			time.Sleep(time.Minute)
			more := r.Text("more", 10*mib)
			begins, end := context.WithTimeout(ctx, time.Second)
			defer end()
			if waited, err := more.Take(begins, 64<<10); waited || err != nil {
				t.Errorf("seed %d: waited %t, %v", seed, waited, err)
			}
			more.Close()
			cancel()
			all.Wait()
			emptyTexts(t, r)
		})
	}
}

func TestAWaitForATextEndsWithItsContext(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := NewTexts(40*mib, 10*mib)
		full := r.Text("a", 40*mib)
		if waited, err := full.Take(t.Context(), 40*mib); waited || err != nil {
			t.Fatal(waited, err)
		}
		ctx, cancel := context.WithTimeout(t.Context(), time.Second)
		defer cancel()
		late := r.Text("b", 10*mib)
		if waited, err := late.Take(ctx, mib); !waited || err != context.DeadlineExceeded {
			t.Errorf("waited %t, %v", waited, err)
		}
		late.Close()
		full.Close()
		emptyTexts(t, r)
	})
}

// bank is a Lender of free bytes.
type bank struct {
	free, lent int64
	wanted     bool
	changed    func()
}

func (l *bank) Lend(n int64) bool {
	if l.wanted || l.lent+n > l.free {
		return false
	}
	l.lent += n
	return true
}

func (l *bank) GiveBack(n int64) { l.lent -= n }
func (l *bank) Wanted() bool     { return l.wanted }
func (l *bank) Notify(f func())  { l.changed = f }

// Nothing happens in a room while its lender gets free memory, or needs what it has lent.
func TestALenderWakesTheRooms(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		texts, lender := NewTexts(40, 10), &bank{}
		texts.Borrow(lender)
		full := texts.Text("a", 40)
		full.Take(t.Context(), 40)
		workLender := &bank{}
		work := New(40, 0).Borrow(workLender, 10)
		slow := work.Share("a")
		slow.Grow(40)
		slow.Keep(35)

		var served atomic.Int32
		text, share := texts.Text("b", 10), work.Share("b")
		go func() { text.Take(t.Context(), 10); served.Add(1) }()
		go func() { _ = share.Wait(t.Context(), 10); served.Add(1) }()
		synctest.Wait()
		if n := served.Load(); n != 0 {
			t.Fatalf("%d were served in a full room", n)
		}
		lender.free, workLender.free = 60, 60
		lender.changed()
		workLender.changed()
		synctest.Wait()
		if n := served.Load(); n != 2 {
			t.Fatalf("%d of 2 were served after the lenders got memory", n)
		}
		full.Close()
		slow.Close()
		text.Close()
		share.Close()
	})
}

// A room keeps a part of its loan for the next calls, until the lender needs it.
func TestALenderGetsBackWhatIsFree(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		lender := &bank{free: 60}
		r := NewTexts(40, 10)
		r.Borrow(lender)
		var texts []*Text
		for range 6 {
			text := r.Text("a", 10)
			text.Take(t.Context(), 10)
			texts = append(texts, text)
		}
		before := lender.lent
		texts[0].Close()
		texts[1].Close()
		kept := lender.lent
		if before == 0 || kept == 0 || kept == before {
			t.Fatalf("%d of %d are lent while nobody needs them", kept, before)
		}
		lender.wanted = true
		lender.changed()
		if lender.lent >= kept {
			t.Error("the lender needs its memory and got nothing back")
		}
		for _, text := range texts[2:] {
			text.Close()
		}
		if lender.lent != 0 {
			t.Errorf("%d are lent at the end", lender.lent)
		}
	})
}

func TestTextsBorrowWhatTheyNeedAndGiveItBack(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const usual = 10
		r, lender := NewTexts(40, usual), &bank{free: 60}
		r.Borrow(lender)
		var texts []*Text
		take := func(n int64) bool {
			text := r.Text("a", usual)
			texts = append(texts, text)
			ctx, cancel := context.WithTimeout(t.Context(), time.Second)
			defer cancel()
			_, err := text.Take(ctx, n)
			return err == nil
		}
		for range 2 {
			if !take(usual) {
				t.Fatal("no room for a text")
			}
			texts[len(texts)-1].Arrived(usual)
		}
		for i := range 5 {
			if !take(usual) {
				t.Fatalf("text %d got no memory of the lender, who gave %d", i, lender.lent)
			}
			texts[len(texts)-1].Arrived(usual)
		}
		if lender.lent == 0 {
			t.Fatal("70 bytes in a room of 40, and nothing is lent")
		}
		for take(usual) {
			texts[len(texts)-1].Arrived(usual)
			if len(texts) > 20 {
				t.Fatal("the lender has no limit")
			}
		}
		if lender.lent != lender.free {
			t.Errorf("a text waits, and %d of %d are lent", lender.lent, lender.free)
		}

		// The owner wants it: what the texts free goes back, and not to texts that wait.
		lender.wanted = true
		waits := r.Text("b", usual)
		got := make(chan error)
		go func() { _, err := waits.Take(t.Context(), usual); got <- err }()
		synctest.Wait()
		before := lender.lent
		for _, text := range texts[:3] {
			text.Close()
		}
		if lender.lent > before-2*usual {
			t.Errorf("three texts ended, and the owner that waits got %d back", before-lender.lent)
		}
		for _, text := range texts[3:] {
			text.Close()
		}
		if err := <-got; err != nil {
			t.Error(err)
		}
		waits.Close()
		if lender.lent != 0 || r.limit != 40 || r.used != 0 {
			t.Errorf("at the end %d are lent, the room is %d and holds %d", lender.lent, r.limit, r.used)
		}
	})
}
