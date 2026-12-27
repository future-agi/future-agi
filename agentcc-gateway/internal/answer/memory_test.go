package answer

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"testing/iotest"
	"testing/synctest"
	"time"
)

const mib = 1 << 20

var chatWeight = Weight{Work: 5, Sent: 2}

// allFree fails when anything still holds a part of m.
func allFree(t *testing.T, m *Memory) {
	t.Helper()
	text, share := m.texts.Text("check", 4*usualText), m.work.Share("check")
	ctx, cancel := context.WithTimeout(t.Context(), time.Second)
	defer cancel()
	if waited, err := text.Take(ctx, 4*usualText); waited || err != nil {
		t.Errorf("a text still holds memory: waited %t, %v", waited, err)
	}
	if !share.Grow(m.most) {
		t.Error("the work on an answer still holds memory")
	}
	text.Close()
	share.Close()
}

func known(text string) *http.Response {
	return &http.Response{Body: io.NopCloser(strings.NewReader(text)), ContentLength: int64(len(text))}
}

func TestReadReturnsTheTextOfEveryLength(t *testing.T) {
	m := NewMemory(1)
	for _, n := range []int{0, 1, firstPiece - 1, firstPiece, firstPiece + 1, SmallText - 1, SmallText, SmallText + 1, 200_000, mib, 3*mib + 5} {
		t.Run(strconv.Itoa(n), func(t *testing.T) {
			text := `"` + strings.Repeat("x", n)
			for _, most := range []int64{100_000, 10 * mib} {
				want := text[:min(most, int64(len(text)))]
				for name, resp := range map[string]*http.Response{
					"length": known(text), "no length": response(strings.NewReader(text)), "in halves": response(iotest.HalfReader(strings.NewReader(text))),
					"unpacked": {Body: io.NopCloser(strings.NewReader(text)), ContentLength: int64(len(text)) / 9, Uncompressed: true},
					"empty":    {Body: http.NoBody},
				} {
					want := want
					if name == "empty" {
						want = ""
					}
					ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
					got, err := Read(ctx, resp, most)
					if err != nil || string(got) != want {
						t.Errorf("%s, at most %d: %d bytes and %v, want %d", name, most, len(got), err, len(want))
					}
					if done(); !ProviderFinishedInTime(ctx) {
						t.Errorf("%s: the answer was not read in full", name)
					}
				}
			}
		})
	}
	allFree(t, m)
}

func TestReadKeepsTheErrorAndWhatCame(t *testing.T) {
	m, text := NewMemory(1), strings.Repeat("x", 300_000)
	ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
	defer done()
	resp := response(io.MultiReader(strings.NewReader(text), iotest.ErrReader(io.ErrUnexpectedEOF)))
	if got, err := Read(ctx, resp, 10*mib); err != io.ErrUnexpectedEOF || string(got) != text || ProviderFinishedInTime(ctx) || HasWaited(err) {
		t.Errorf("%d bytes and %v, in full %t", len(got), err, ProviderFinishedInTime(ctx))
	}
	allFree(t, m)
}

// waitUntil is a body that gives nothing until ctx ends or for d, and then err.
type waitUntil struct {
	ctx context.Context
	d   time.Duration
	err error
}

func (w waitUntil) Read([]byte) (int, error) {
	select {
	case <-w.ctx.Done():
		return 0, w.ctx.Err()
	case <-time.After(w.d):
		return 0, w.err
	}
}

// An error says nothing about the provider only when the gateway let the answer wait for a
// good part of its time.
func TestOnlyALongWaitExcusesTheProvider(t *testing.T) {
	broken := errors.New("connection reset")
	for _, tc := range []struct {
		name  string
		full  time.Duration // how long others hold all the memory for texts
		then  time.Duration // how long the provider sends nothing after that
		end   error
		waits bool
	}{
		{"the time ends during the wait", time.Hour, 0, context.DeadlineExceeded, true},
		{"the provider hangs, no wait", 0, time.Hour, context.DeadlineExceeded, false},
		{"the provider hangs after a short wait", 900 * time.Millisecond, time.Hour, context.DeadlineExceeded, false},
		{"the provider hangs after a long wait", 1100 * time.Millisecond, time.Hour, context.DeadlineExceeded, true},
		{"the connection breaks after a long wait", 5 * time.Second, time.Second, broken, true},
		{"the connection breaks, no wait", 0, time.Second, broken, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				m := NewMemory(1)
				others := m.texts.Text("others", 4*usualText)
				if tc.full > 0 {
					_, _ = others.Take(t.Context(), 4*usualText)
				}
				time.AfterFunc(tc.full, others.Close)
				ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
				defer done()
				call, cancel := context.WithTimeout(ctx, 10*time.Second) // as the client of the provider has it
				defer cancel()
				resp := response(io.MultiReader(strings.NewReader(strings.Repeat("x", 100_000)), waitUntil{call, tc.then, broken}))
				resp.Request = (&http.Request{}).WithContext(call)
				start := time.Now()
				_, err := Read(ctx, resp, 10*mib)
				if !errors.Is(err, tc.end) || HasWaited(err) != tc.waits {
					t.Errorf("%v, waited %t; want %v, %t", err, HasWaited(err), tc.end, tc.waits)
				}
				if whole, own := time.Since(start), Elapsed(ctx, start); own != whole-min(tc.full, 10*time.Second) {
					t.Errorf("of %v the provider needed %v", whole, own)
				}
				synctest.Wait()
				time.Sleep(time.Hour)
				allFree(t, m)
			})
		})
	}
}

// An answer that is here is paid for. It gets its memory also after its call has ended.
func TestAnAnswerThatIsHereIsNotLost(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := NewMemory(1)
		others := m.work.Share("others")
		others.Grow(m.most)
		time.AfterFunc(time.Minute, others.Close)
		ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
		call, cancel := context.WithTimeout(ctx, time.Second)
		defer cancel()
		resp := known(strings.Repeat("x", 9*mib))
		resp.Request = (&http.Request{}).WithContext(call)
		start := time.Now()
		got, err := Read(call, resp, 10*mib)
		if len(got) != 9*mib || err != nil || !ProviderFinishedInTime(ctx) || call.Err() == nil {
			t.Errorf("%d bytes and %v, in full %t", len(got), err, ProviderFinishedInTime(ctx))
		}
		if whole, own := time.Since(start), Elapsed(ctx, start); whole != time.Minute || own != 0 {
			t.Errorf("the call took %v, the provider %v", whole, own)
		}
		done()
		allFree(t, m)
	})
}

func TestARequestHoldsOnlyItsLastAnswer(t *testing.T) {
	m := NewMemory(1)
	ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
	held := func() int64 {
		if share := holderOf(ctx).share; share != nil {
			return share.Held()
		}
		return 0
	}
	read := func(text string) {
		t.Helper()
		if _, err := Read(ctx, known(text), 10*mib); err != nil {
			t.Fatal(err)
		}
	}
	const n = 2 * mib
	if read(strings.Repeat("x", n)); held() != 5*n {
		t.Errorf("holds %d for its work", held())
	}
	if Sent(ctx); held() != 2*n {
		t.Errorf("holds %d while the client reads", held())
	}
	if read(strings.Repeat("x", SmallText)); held() != 0 {
		t.Errorf("a small answer after it holds %d", held())
	}
	if read("[" + strings.Repeat("{},", 20_000) + "{}]"); held() < 20*mib {
		t.Errorf("a small text with many entries holds %d", held())
	}
	if read(strings.Repeat("x", 10*mib)); held() != 50*mib {
		t.Errorf("another attempt holds %d", held())
	}
	own, ownDone := WithOwnMemory(ctx, ctx)
	if _, err := Read(own, known(strings.Repeat("x", n)), 10*mib); err != nil || held() != 50*mib {
		t.Errorf("an answer of a call inside the request: %v, the request holds %d", err, held())
	}
	ownDone()
	done()
	allFree(t, m)
	if read(strings.Repeat("x", n)); held() != 0 {
		t.Error("an answer after the end of the request holds something")
	}
}

// Two answers of one request do not wait for each other.
func TestARequestCanReadTwoAnswersAtOnce(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := NewMemory(1)
		ctx, done := WithMemory(t.Context(), m, "a", Weight{Work: 7, Sent: 3})
		ends := make(chan error)
		for range 2 {
			go func() {
				_, err := Read(ctx, known(strings.Repeat("x", 10*mib)), 10*mib)
				ends <- err
			}()
		}
		for range 2 {
			if err := <-ends; err != nil {
				t.Error(err)
			}
		}
		done()
		allFree(t, m)
	})
}

// The clients of two callers read their large answers slowly, and more of these wait. A
// third caller goes on as if they were not there.
func TestSlowClientsDoNotKeepAnotherCallerWaiting(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := NewMemory(1)
		ends := make(chan struct{})
		for i := range 40 {
			go func() {
				ctx, done := WithMemory(t.Context(), m, "slow"+strconv.Itoa(i%2), chatWeight)
				if _, err := Read(ctx, response(bytes.NewReader(make([]byte, 9*mib))), 10*mib); err != nil {
					t.Error(err)
				}
				Sent(ctx)
				time.Sleep(90 * time.Second)
				done()
				ends <- struct{}{}
			}()
		}
		synctest.Wait()
		for i := range 100 {
			ctx, done := WithMemory(t.Context(), m, "third", chatWeight)
			start := time.Now()
			if _, err := Read(ctx, response(bytes.NewReader(make([]byte, []int{200_000, 1_000_000}[i%2]))), 10*mib); err != nil {
				t.Error(err)
			}
			if waited := time.Since(start); waited > 0 {
				t.Errorf("answer %d waited %v", i, waited)
			}
			Sent(ctx)
			done()
			time.Sleep(200 * time.Millisecond)
		}
		for range 40 {
			<-ends
		}
		allFree(t, m)
	})
}

// A large answer whose length is known asks for all its memory at once. Small answers of
// other callers that never stop do not keep it waiting for long.
func TestALargeAnswerOfKnownLengthIsNotPassedForEver(t *testing.T) {
	for _, size := range []int{9 * mib, 25 * mib, 50 * mib} {
		t.Run(strconv.Itoa(size/mib), func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				m := NewMemory(1)
				stop := make(chan struct{})
				for i := range 200 { // more than there is memory for at once
					go func() {
						for n := 0; ; n++ {
							select {
							case <-stop:
								return
							default:
							}
							ctx, done := WithMemory(t.Context(), m, "small"+strconv.Itoa(i%3), chatWeight)
							text := io.MultiReader(bytes.NewReader(make([]byte, 150_000)), waitUntil{ctx, time.Second, io.EOF}, bytes.NewReader(make([]byte, 50_000)))
							if _, err := Read(ctx, response(text), 10*mib); err != nil {
								t.Error(err)
							}
							time.Sleep(time.Second)
							Sent(ctx)
							done()
						}
					}()
				}
				time.Sleep(10 * time.Second)
				ctx, done := WithMemory(t.Context(), m, "large", Weight{Work: 2, Sent: 1})
				start := time.Now()
				text, err := Read(ctx, known(strings.Repeat("x", size)), 64*mib)
				if waited := time.Since(start); err != nil || len(text) != size || waited > 15*time.Second {
					t.Errorf("%d bytes and %v after %v", len(text), err, waited)
				}
				done()
				close(stop)
				synctest.Wait()
				time.Sleep(time.Minute)
				allFree(t, m)
			})
		})
	}
}

type readerFunc func([]byte) (int, error)

func (f readerFunc) Read(p []byte) (int, error) { return f(p) }

// A text whose length is known needs no more than that, whatever its reader takes.
func TestATextNeedsNoMoreThanItsLength(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := NewMemory(1)
		var begun atomic.Int32
		end := make(chan struct{})
		for range 5 {
			go func() {
				ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
				defer done()
				first := readerFunc(func([]byte) (int, error) { begun.Add(1); <-end; return 0, io.EOF })
				body := io.MultiReader(first, strings.NewReader(strings.Repeat("x", 4*mib)))
				if _, err := Read(ctx, &http.Response{Body: io.NopCloser(body), ContentLength: 4 * mib}, 50*mib); err != nil {
					t.Error(err)
				}
			}()
		}
		synctest.Wait()
		if n := begun.Load(); n < 4 {
			t.Errorf("%d answers of 4 MiB arrive at once", n)
		}
		close(end)
		synctest.Wait()
		allFree(t, m)
	})
}

// Sound takes memory, and its bytes are no list entries.
func TestSoundTakesMemoryAndIsNotCounted(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := NewMemory(1)
		sound := bytes.Repeat([]byte("[1,"), 7*mib)
		if _, err := (&scan{}).Write(sound); err == nil {
			t.Fatal("as JSON the sound is no answer with too many entries")
		}
		ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
		got, err := ReadSound(ctx, io.NopCloser(bytes.NewReader(sound)), 50*mib)
		if err != nil || !bytes.Equal(got, sound) {
			t.Fatalf("%d bytes, %v", len(got), err)
		}
		if held := holderOf(ctx).share.Held(); held != 2*int64(len(sound)) {
			t.Errorf("the sound holds %d", held)
		}
		Sent(ctx)
		if held := holderOf(ctx).share.Held(); held != int64(len(sound)) {
			t.Errorf("the sound holds %d while the client reads", held)
		}
		// Sound that the gateway made from the answer it holds.
		if got, err = ReadSound(ctx, io.NopCloser(bytes.NewReader(sound)), 9); err != nil || len(got) != 9 || holderOf(ctx).share.Held() == 0 {
			t.Errorf("%d bytes, %v", len(got), err)
		}
		done()
		allFree(t, m)
	})
}

// The provider's time is without each wait of the gateway, once: for memory while the
// answer arrives, for its turn, and for memory after that.
func TestTheTimeOfTheProviderHasNoWaitOfTheGateway(t *testing.T) {
	const arrives, memory, turn, work = 3 * time.Second, 5 * time.Second, 7 * time.Second, 11 * time.Second
	for name, clock := range map[string]func(context.Context) context.Context{
		"a clock for each attempt": func(ctx context.Context) context.Context { ctx, _ = NewProviderDoneClock(ctx); return ctx },
		"no clock":                 func(ctx context.Context) context.Context { return ctx },
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				m := NewMemory(1)
				ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
				defer done()
				ctx = WithTurns(ctx, func(int) func() { time.Sleep(turn); return func() {} })
				// attempt reads an answer that the gateway lets wait, or not, three times.
				attempt := func(ctx context.Context, waits bool, answers int) (whole, own time.Duration) {
					ctx = clock(ctx)
					HoldsPlace(ctx, t, func() {})
					defer LeavesPlace(ctx, t)
					start := time.Now()
					for range answers {
						texts, others := m.texts.Text("others", 4*usualText), m.work.Share("others")
						if waits {
							_, _ = texts.Take(t.Context(), 4*usualText)
							others.Grow(m.most)
							time.AfterFunc(memory, texts.Close)
							time.AfterFunc(memory+arrives+turn+work, others.Close)
						}
						resp := response(io.MultiReader(strings.NewReader(strings.Repeat("x", 9*mib)), waitUntil{t.Context(), arrives, io.EOF}))
						if _, err := Read(ctx, resp, 10*mib); err != nil {
							t.Error(err)
						}
						texts.Close()
						others.Close()
					}
					return time.Since(start), Elapsed(ctx, start)
				}
				if whole, own := attempt(ctx, true, 1); own != arrives || whole != memory+arrives+turn+work {
					t.Errorf("of %v the provider needed %v", whole, own)
				}
				if whole, own := attempt(ctx, false, 1); own != arrives || whole != arrives+turn {
					t.Errorf("of the %v of a second attempt the provider needed %v", whole, own)
				}
				// Between two answers of one attempt nobody tells what was whose time.
				if whole, own := attempt(ctx, false, 2); own != 2*arrives+turn || whole != 2*(arrives+turn) {
					t.Errorf("of %v for two answers the provider needed %v", whole, own)
				}
			})
		})
	}
}

// The request hears about an answer that a call inside it lets wait, as about its own, but
// not after its end: then its client has the answer.
func TestTheRequestKnowsOfTheLateAnswersOfItsCalls(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := NewMemory(1)
		type told struct {
			late  time.Duration
			waits bool
		}
		for name, tc := range map[string]struct {
			ends time.Duration // of the request
			want []told
		}{
			"the request waits for the call": {time.Hour, []told{{0, true}, {time.Minute, false}}},
			"the call outlives the request":  {time.Second, []told{{0, true}, {0, false}}},
		} {
			full := m.work.Share("b")
			if !full.Grow(m.most) {
				t.Fatal("the memory is not free")
			}
			time.AfterFunc(time.Minute, full.Close)
			ctx, done := WithMemory(t.Context(), m, "a", Weight{Work: 5, Sent: 2})
			var got []told
			WhenLate(ctx, func(late time.Duration, waits bool) { got = append(got, told{late, waits}) })
			time.AfterFunc(tc.ends, done)
			own, ownDone := WithOwnMemory(ctx, ctx)
			if _, err := Read(own, known(strings.Repeat("x", 5*mib)), 10*mib); err != nil {
				t.Fatal(err)
			}
			ownDone()
			time.Sleep(time.Hour)
			if !slices.Equal(got, tc.want) {
				t.Errorf("%s: %v", name, got)
			}
		}
		allFree(t, m)
	})
}

// An answer that is decoded as it comes takes its parts too, also one that is too large.
func TestADecodedAnswerTakesItsMemory(t *testing.T) {
	m := NewMemory(1)
	ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
	var text string
	err := DecodeInTurn(ctx, known(`"`+strings.Repeat("x", 2*mib-2)+`"`), 10*mib, &text)
	if held := holderOf(ctx).share.Held(); err != nil || len(text) != 2*mib-2 || held != 5*2*mib {
		t.Errorf("%d bytes, %v, holds %d", len(text), err, held)
	}
	if err := DecodeInTurn(ctx, known(strings.Repeat("x", 3*mib)), 2*mib, &text); !errors.Is(err, ErrTooLarge) {
		t.Errorf("a text that is too large: %v", err)
	}
	done()
	allFree(t, m)
}
