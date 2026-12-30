package streaming

import (
	"fmt"
	"strings"
	"testing"
	"testing/synctest"
	"time"
)

// lineWithoutUsher is a line in which the test says who goes on (take).
func lineWithoutUsher() *line {
	l := newLine()
	l.start.Do(func() {})
	l.busy = true
	return l
}

func closed() <-chan struct{} {
	c := make(chan struct{})
	close(c)
	return c
}

func TestLineOrder(t *testing.T) {
	now := time.Now()
	ago := func(seconds int) time.Time { return now.Add(-time.Duration(seconds) * time.Second) }
	stream := func(k kind, came, from, since int) *turn {
		return &turn{kind: k, came: ago(came), from: ago(from), of: Stream{Since: ago(since)}}
	}
	named := map[*turn]string{}
	l, count := lineWithoutUsher(), 0
	add := func(name string, x *turn) { named[x] = name; l.join(placeOf(x)); count++ }
	gone := stream(largeStream, 0, 0, 0)
	done := make(chan struct{})
	gone.of.Done = done
	add("young large", stream(largeStream, 9, 9, 10))
	add("old large", stream(largeStream, 1, 1, 90))
	add("late small", stream(smallStream, 3, 3, 80))
	add("early small", stream(smallStream, 4, 4, 5))
	add("late open", stream(openStream, 1, 1, 80))
	add("early open", stream(openStream, 2, 30, 5)) // it is never overdue
	add("overdue", stream(largeStream, 2, 21, 1))
	add("longer overdue", stream(smallStream, 2, 25, 1))
	add("gone", gone)
	close(done)
	var got []string
	for range count {
		got = append(got, named[l.take(now)])
	}
	if want := "gone, longer overdue, overdue, early open, late open, early small, late small, old large, young large"; strings.Join(got, ", ") != want {
		t.Errorf("got  %s\nwant %s", strings.Join(got, ", "), want)
	}
	if l.take(now) != nil || l.busy {
		t.Error("the line is not over when nobody waits")
	}
}

// A stream whose text is withheld has nothing to flush. It has worked, and gives way too.
func TestAStreamThatWithholdsItsTextGivesWay(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		log := &flushLog{}
		f := NewFlusher(log, Stream{})
		f.line = lineWithoutUsher()
		f.Withheld(1)
		go f.Rest()
		synctest.Wait()
		x := f.line.take(time.Now())
		if x == nil {
			t.Fatal("the stream did not wait for its turn")
		}
		x.next <- struct{}{}
		synctest.Wait()
		f.Rest() // it has done nothing since: this waits for no turn
		if len(*log) != 0 {
			t.Errorf("a flush without an event: %v", *log)
		}
	})
}

// The end of a stream sends what is left, and waits for no turn.
func TestTheEndOfAStreamWaitsForNoTurn(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		log := &flushLog{}
		f := NewFlusher(log, Stream{})
		f.line, f.begun = lineWithoutUsher(), true
		f.Sent(1)
		go f.End()
		synctest.Wait()
		if len(*log) != 1 {
			t.Errorf("flushes at the end: %v", *log)
		}
		if x := f.line.take(time.Now()); x != nil {
			t.Error("the end waited for a turn")
			x.next <- struct{}{}
		}
	})
}

// Held streams that are overdue always wait here. One that a client reads still gets every
// fourth turn.
func TestOverdueStreamsLetOthersGoOn(t *testing.T) {
	l, now := lineWithoutUsher(), time.Now()
	join := func(k kind) {
		l.join(placeOf(&turn{kind: k, came: now, from: now.Add(-time.Hour), of: Stream{Since: now}}))
	}
	join(openStream)
	for range 20 {
		join(largeStream)
	}
	var got strings.Builder
	for range 16 {
		x := l.take(now)
		fmt.Fprint(&got, map[kind]string{openStream: "o", largeStream: "h"}[x.kind])
		join(x.kind)
	}
	if got.String() != strings.Repeat("hhho", 4) {
		t.Errorf("got %s", got.String())
	}
}

// Streams that nobody holds always wait here. A held one still gets every fourth turn.
func TestHeldStreamsGetEveryFourthTurn(t *testing.T) {
	l, now := lineWithoutUsher(), time.Now()
	join := func(k kind) { l.join(placeOf(&turn{kind: k, came: now, from: now, of: Stream{Since: now}})) }
	for range 5 {
		join(openStream)
		join(largeStream)
	}
	var got strings.Builder
	for range 16 {
		x := l.take(now)
		fmt.Fprint(&got, map[kind]string{openStream: "o", largeStream: "h"}[x.kind])
		join(x.kind)
	}
	if got.String() != strings.Repeat("oooh", 4) {
		t.Errorf("got %s", got.String())
	}
}

// The end of a stream is work too. So streams that only have to end wait for their turn like
// all others, and one goes on at a time.
func TestStreamsWhoseClientsLeftEndOneByOne(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		l, done, went := lineWithoutUsher(), make(chan struct{}), 0
		for range 10 {
			go func() {
				l.wait(&turn{of: Stream{Done: done}, came: time.Now(), next: make(chan struct{}, 1)})
				went++
			}()
		}
		synctest.Wait()
		close(done)
		synctest.Wait()
		for i := range 10 {
			if went != i {
				t.Fatalf("%d streams went on in %d turns", went, i)
			}
			l.take(time.Now()).next <- struct{}{}
			synctest.Wait()
		}
		if ended := l.turns[endedRank].Load(); ended != 10 {
			t.Errorf("the line knew of %d streams that they had ended", ended)
		}
	})
}

// kindsOf relays events of these sizes, one a turn, and says what the stream was each time.
func kindsOf(f *Flusher, event func(int), sizes ...int) string {
	var got []string
	for _, size := range sizes {
		event(size)
		go f.Rest()
		synctest.Wait()
		x := f.line.take(time.Now())
		got = append(got, map[kind]string{openStream: "open", smallStream: "small", largeStream: "large"}[x.kind])
		x.next <- struct{}{}
		synctest.Wait()
	}
	return strings.Join(got, " ")
}

func flusherIn(l *line, held func() bool) *Flusher {
	f := NewFlusher(noFlush{}, Stream{Held: held})
	f.line = l
	f.begun = true // no flush for the first event
	return f
}

func TestWhatAStreamIsInTheLine(t *testing.T) {
	yes, sent := func() bool { return true }, (*Flusher).Sent
	for _, tc := range []struct {
		name  string
		held  func() bool
		event func(*Flusher, int)
		sizes []int
		want  string
	}{
		{"never held", nil, sent, []int{100, 70 << 10, 100}, "open open open"},
		{"no longer held", func() bool { return false }, sent, []int{100, 100}, "open open"},
		{"held", yes, sent, []int{100, 60 << 10, 5 << 10, 100}, "small small large large"},
		{"held, and withheld", yes, (*Flusher).Withheld, []int{100, 60 << 10, 5 << 10, 100}, "small small large large"},
		// It has a part of the memory for answers until the small event after the large one.
		{"held, with large events", yes, sent, []int{100, 70 << 10, 100, 100, 70 << 10, 70 << 10, 100, 100}, "small open open large open open open large"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				f := flusherIn(lineWithoutUsher(), tc.held)
				if got := kindsOf(f, func(size int) { tc.event(f, size) }, tc.sizes...); got != tc.want {
					t.Errorf("got  %s\nwant %s", got, tc.want)
				}
			})
		})
	}
}

// round is one turn of f: an event, a wait in the line, and then one for the provider. It
// says whether f was overdue when it went on.
func round(f *Flusher, event func(int), size int, inLine, provider time.Duration) (late bool) {
	event(size)
	go f.Rest()
	time.Sleep(inLine)
	synctest.Wait()
	now := time.Now()
	x := f.line.take(now)
	p := placeOf(x)
	rank, _ := p.rank(int64(now.Sub(began)))
	late = rank == overdueRank
	x.next <- struct{}{}
	synctest.Wait()
	time.Sleep(provider)
	return late
}

// Its provider brings little, so it never has 16 KiB in 20 seconds.
func TestTheStreamOfASlowProviderIsNotOverdue(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		f := flusherIn(lineWithoutUsher(), func() bool { return true })
		for i := range 160 {
			if round(f, f.Sent, 100, 300*time.Millisecond, time.Second) {
				t.Fatalf("overdue at event %d", i)
			}
		}
	})
}

// Its provider is always ahead. When it has waited for 20 seconds it stays overdue until it
// has had its 16 KiB, not only for one event.
func TestAnOverdueStreamGetsOn(t *testing.T) {
	for name, event := range map[string]func(*Flusher, int){"relayed": (*Flusher).Sent, "withheld": (*Flusher).Withheld} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				f, events := flusherIn(lineWithoutUsher(), func() bool { return true }), 1
				next := func(size int) { event(f, size) }
				for ; !round(f, next, 100, 500*time.Millisecond, time.Millisecond); events++ {
					if events > 50 {
						t.Fatal("it waited for 25 seconds and is not overdue")
					}
				}
				if events < 39 {
					t.Errorf("overdue after %d waits of half a second", events)
				}
				for ; events*100 < enough-100; events++ {
					if !round(f, next, 100, 20*time.Millisecond, time.Millisecond) {
						t.Fatalf("no longer overdue after %d of %d bytes", events*100, enough)
					}
				}
				if round(f, next, 100, 20*time.Millisecond, 0) {
					t.Error("still overdue when it has had enough")
				}
			})
		})
	}
}

func TestAStreamAloneNeverWaits(t *testing.T) {
	l := newLine()
	l.start.Do(func() {}) // nobody would let it go on
	f := flusherIn(l, nil)
	f.Sent(1)
	f.Rest()
	if len(l.all) != 0 {
		t.Error("it waits")
	}
}

func TestLineMetrics(t *testing.T) {
	l := lineWithoutUsher()
	now := time.Now()
	for _, x := range []*turn{{of: Stream{Done: closed()}}, {}, {kind: smallStream, from: now}, {kind: smallStream, from: now.Add(-time.Hour)}} {
		l.join(placeOf(x))
	}
	for range 3 {
		l.take(now)
	}
	got := map[string]float64{}
	for _, family := range l.metrics() {
		for _, sample := range family.Samples {
			got[family.Name+sample.Labels["kind"]] = sample.Value
		}
	}
	want := map[string]float64{"agentcc_streams_waiting": 1, "agentcc_stream_turns_totalended": 1, "agentcc_stream_turns_totaloverdue": 1, "agentcc_stream_turns_totalopen": 1, "agentcc_stream_turns_totalheld": 0}
	if fmt.Sprint(got) != fmt.Sprint(want) {
		t.Errorf("got  %v\nwant %v", got, want)
	}
}

// One organization has many large streams, the other one, which came last. They take turns, and
// each lets its oldest request go first.
func TestOrganizationsTakeTurns(t *testing.T) {
	l, now := lineWithoutUsher(), time.Now()
	join := func(org string, since int) {
		of := Stream{Org: org, Since: now.Add(time.Duration(since) * time.Second)}
		l.join(placeOf(&turn{kind: largeStream, came: now, from: now, of: of}))
	}
	for since := range 5 {
		join("a", since)
	}
	join("b", 9)
	var got []string
	for range 8 {
		now = now.Add(time.Millisecond)
		x := l.take(now)
		got = append(got, fmt.Sprint(x.of.Org, x.of.Since.Sub(now.Truncate(0)).Round(time.Second)))
		l.join(placeOf(x))
	}
	if want := "a0s b9s a0s b9s a0s b9s a0s b9s"; strings.Join(got, " ") != want {
		t.Errorf("got  %s\nwant %s", strings.Join(got, " "), want)
	}
	for l.take(now) != nil {
	}
	if len(l.orgs) != 0 {
		t.Errorf("the line is over and still knows %d organizations", len(l.orgs))
	}
}

func BenchmarkTurn(b *testing.B) {
	for _, count := range []int{300, 1024} {
		b.Run(fmt.Sprint(count), func(b *testing.B) {
			l, now := lineWithoutUsher(), time.Now()
			for i := range count {
				since := now.Add(time.Duration(i*7919%count) * time.Millisecond)
				l.join(placeOf(&turn{kind: largeStream, came: now, from: now, of: Stream{Since: since, Org: fmt.Sprint(i % 7), Done: make(chan struct{})}}))
			}
			for b.Loop() {
				now = now.Add(time.Millisecond / 2)
				t := l.take(now)
				t.came, t.from = now, now
				l.join(placeOf(t))
			}
		})
	}
}
