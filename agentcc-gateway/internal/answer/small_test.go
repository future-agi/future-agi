package answer

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/room"
)

const (
	smallRoom, begunRoom = 16 * mib, 40 * mib
	small                = 100_000 // on every way that an answer can take
)

var toolWeight = Weight{Work: 7, Sent: 3}

// withSmall is the memory of a gateway with rooms for small answers.
func withSmall() *Memory {
	m := NewMemory(1)
	m.KeepSmall(smallRoom, begunRoom)
	return m
}

// empty reports whether nothing holds a part of r, a room of size bytes.
func empty(r *room.Room, size int64) bool {
	a, b := r.Share("check a"), r.Share("check b")
	defer a.Close()
	defer b.Close()
	return a.Grow(size-size/4) && b.Grow(size/4)
}

func allFreeWithSmall(t *testing.T, m *Memory) {
	t.Helper()
	if !empty(m.small, smallRoom) || !empty(m.begun, begunRoom) {
		t.Error("a small answer, or the begin of a large one still holds memory")
	}
	allFree(t, m)
}

// holds makes caller hold n bytes of r.
func holds(t *testing.T, r *room.Room, caller string, n int64) (free func()) {
	t.Helper()
	share := r.Share(caller)
	if !share.Grow(n) {
		t.Fatalf("%s gets no %d bytes", caller, n)
	}
	return share.Close
}

// onBounded is resp, of the call of ctx, on a connection whose buffer cannot grow.
func onBounded(ctx context.Context, resp *http.Response) *http.Response {
	resp.Request = new(http.Request).WithContext(context.WithValue(ctx, boundedKey{}, true))
	return resp
}

// http2 is resp over HTTP/2.
func http2(resp *http.Response) *http.Response {
	resp.ProtoMajor = 2
	return resp
}

// stalls is an answer without a length that stops after size bytes until end is closed.
func stalls(size int, end chan struct{}) *http.Response {
	return http2(response(io.MultiReader(bytes.NewReader(make([]byte, size)), readerFunc(func([]byte) (int, error) { <-end; return 0, io.EOF }))))
}

// tool reads an answer of a tool as the gateway does, in pieces, and gives the events that
// hold its memory.
func tool(ctx context.Context, events bool, length int64) (*Events, func(text string) error) {
	return toolOf(ctx, onBounded(ctx, &http.Response{ProtoMajor: 1, ContentLength: length}), events)
}

func toolOf(ctx context.Context, resp *http.Response, events bool) (*Events, func(text string) error) {
	e := NewAnswerEvents(ctx, resp, events, noPause)
	return e, func(text string) error {
		for piece := range slices.Chunk([]byte(text), 32<<10) {
			if err := errors.Join(e.Next(ctx), e.Arrived(ctx, piece)); err != nil {
				return err
			}
		}
		return nil
	}
}

// ways are the ways in which an answer of size bytes can arrive.
func ways(size int) map[string]func(ctx context.Context) error {
	text := strings.Repeat("x", size)
	read := func(resp func() *http.Response) func(ctx context.Context) error {
		return func(ctx context.Context) error { _, err := Read(ctx, resp(), 10*mib); return err }
	}
	return map[string]func(ctx context.Context) error{
		"with a length":    read(func() *http.Response { return known(text) }),
		"without a length": read(func() *http.Response { return onBounded(context.Background(), response(strings.NewReader(text))) }),
		"over HTTP/2":      read(func() *http.Response { return http2(response(strings.NewReader(text))) }),
		"of an agent": func(ctx context.Context) error {
			var got string
			return DecodeInTurn(ctx, onBounded(ctx, response(strings.NewReader(`"`+text[2:]+`"`))), 10*mib, &got)
		},
		"of an agent over HTTP/2": func(ctx context.Context) error {
			var got string
			return DecodeInTurn(ctx, http2(response(strings.NewReader(`"`+text[2:]+`"`))), 10*mib, &got)
		},
		"of a tool": func(ctx context.Context) error {
			e, arrive := tool(ctx, false, -1)
			defer e.Close()
			return errors.Join(arrive(text), e.Whole(ctx))
		},
		"of a tool on a stream": func(ctx context.Context) error {
			e, arrive := tool(ctx, true, -1)
			defer e.Close()
			return arrive(sseEvent(size))
		},
	}
}

// Large answers of a caller wait for their texts, or for the work on them. Its small ones
// go on, and so do those of others.
func TestSmallAnswersDoNotWaitForLargeOnes(t *testing.T) {
	for name, fill := range map[string]func(t *testing.T, m *Memory, end chan struct{}){
		"for their texts": func(t *testing.T, m *Memory, end chan struct{}) {
			for range 60 {
				go func() {
					ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
					defer done()
					if _, err := Read(ctx, stalls(3*mib, end), 10*mib); err != nil {
						t.Error(err)
					}
				}()
			}
		},
		"for their work": func(t *testing.T, m *Memory, end chan struct{}) {
			free := holds(t, m.work, "others", m.most)
			go func() { <-end; free() }()
			for range 3 {
				go func() {
					ctx, done := WithMemory(t.Context(), m, "a", toolWeight)
					defer done()
					if _, err := Read(ctx, known(strings.Repeat("x", 8*mib)), 10*mib); err != nil {
						t.Error(err)
					}
				}()
			}
		},
	} {
		for way, read := range ways(small) {
			t.Run(name+"/"+way, func(t *testing.T) {
				synctest.Test(t, func(t *testing.T) {
					m, end := withSmall(), make(chan struct{})
					fill(t, m, end)
					synctest.Wait()
					for _, caller := range []string{"a", "b"} {
						ctx, done := WithMemory(t.Context(), m, caller, toolWeight)
						call, leave := context.WithTimeout(ctx, time.Minute)
						start := time.Now()
						if err := read(call); err != nil || time.Since(start) > 0 {
							t.Errorf("the small answer of %s: %v after %v", caller, err, time.Since(start))
						}
						leave()
						done()
					}
					close(end)
					synctest.Wait()
					allFreeWithSmall(t, m)
				})
			})
		}
	}
}

// A text that proves to be large leaves the room for small answers while it waits. Without
// a place for its begin it stays there, and it still ends.
func TestALargeTextLeavesTheRoomForSmallAnswers(t *testing.T) {
	for _, full := range []bool{false, true} {
		reads := ways(mib)
		for way, read := range ways(300_000) {
			reads["just large, "+way] = read
		}
		for way, read := range reads {
			if strings.HasSuffix(way, "with a length") {
				continue // never there, see TestAKnownLengthKeepsALargeTextOut
			}
			t.Run(way+map[bool]string{true: ", no place for its begin"}[full], func(t *testing.T) {
				synctest.Test(t, func(t *testing.T) {
					m := withSmall()
					texts := m.texts.Text("others", 4*usualText)
					_, _ = texts.Take(t.Context(), 4*usualText)
					free := func() {}
					if full {
						one, two := holds(t, m.begun, "others", 30*mib), holds(t, m.begun, "more", 10*mib)
						free = func() { one(); two() }
					}
					ctx, done := WithMemory(t.Context(), m, "a", toolWeight)
					ends := make(chan error, 1)
					go func() { ends <- read(ctx) }()
					synctest.Wait()
					if len(ends) > 0 {
						t.Fatal("it did not wait for its place")
					}
					if left := empty(m.small, smallRoom); left == full {
						t.Errorf("it has left the room for small answers: %t", left)
					}
					if !full && empty(m.begun, begunRoom) {
						t.Error("nothing counts what has arrived of it")
					}
					texts.Close()
					if err := <-ends; err != nil {
						t.Error(err)
					}
					free()
					if !empty(m.small, smallRoom) || !empty(m.begun, begunRoom) {
						t.Error("with its place among the large ones it still holds its begin")
					}
					done()
					allFreeWithSmall(t, m)
				})
			})
		}
	}
}

// An answer without a length waits earlier over HTTP/1.1 than over HTTP/2, and earliest
// where the buffer of the connection can grow: after what every answer may read. One with a
// length that is too large waits at its begin.
func TestTheLargestSmallAnswer(t *testing.T) {
	const piece = 32 << 10
	growing, known := http.Response{ProtoMajor: 1, ContentLength: -1}, http.Response{ProtoMajor: 1, ContentLength: 1}
	bounded := *onBounded(context.Background(), &http.Response{ProtoMajor: 1, ContentLength: -1})
	zipped := func(resp http.Response) http.Response {
		resp.ContentLength, resp.Uncompressed = 1, true
		return resp
	}
	second := func(resp http.Response) http.Response { return *http2(&resp) }
	model := func(resp http.Response) func(ctx context.Context, body io.Reader, size int64) error {
		return func(ctx context.Context, body io.Reader, size int64) error {
			if resp.Body = io.NopCloser(body); resp.ContentLength > 0 {
				resp.ContentLength = size
			}
			_, err := Read(ctx, &resp, 10*mib)
			return err
		}
	}
	ofTool := func(resp http.Response, events bool) func(ctx context.Context, body io.Reader, size int64) error {
		return func(ctx context.Context, body io.Reader, size int64) error {
			if resp.ContentLength > 0 {
				resp.ContentLength = size
			}
			e, arrive := toolOf(ctx, &resp, events)
			defer e.Close()
			for {
				text := make([]byte, piece)
				if err := e.Next(ctx); err != nil {
					return err
				}
				n, err := body.Read(text)
				if err == io.EOF {
					return e.Whole(ctx)
				}
				if err := arrive(string(text[:n])); err != nil {
					return err
				}
			}
		}
	}
	for name, tc := range map[string]struct {
		most   int64
		before int64 // it has read no more when it waits
		read   func(ctx context.Context, body io.Reader, size int64) error
	}{
		"with a length":                       {smallAnswer, 0, model(known)},
		"without a length":                    {smallUnknown, smallUnknown, model(bounded)},
		"without a length, can grow":          {SmallText, SmallText, model(growing)},
		"length of the zip":                   {smallUnknown, smallUnknown, model(zipped(bounded))},
		"length of the zip, can grow":         {SmallText, SmallText, model(zipped(growing))},
		"HTTP/2, with a length":               {smallAnswer, 0, model(second(known))},
		"HTTP/2, without a length":            {smallAnswer, smallAnswer, model(second(growing))},
		"HTTP/2, length of the zip":           {smallAnswer, smallAnswer, model(second(zipped(growing)))},
		"a tool, with a length":               {smallAnswer, SmallText + piece, ofTool(known, false)},
		"a tool, without a length":            {smallUnknown, smallUnknown + piece, ofTool(bounded, false)},
		"a tool, without a length, can grow":  {SmallText, SmallText + piece, ofTool(growing, false)},
		"a tool, length of the zip, can grow": {SmallText, SmallText + piece, ofTool(zipped(growing), false)},
		"a tool on a stream":                  {smallUnknown, smallUnknown + piece, ofTool(bounded, true)},
		"a tool on a stream, can grow":        {SmallText, SmallText + piece, ofTool(growing, true)},
		"a tool on a stream with a length":    {SmallText, SmallText + piece, ofTool(known, true)},
	} {
		for _, size := range []int64{tc.most - 1, tc.most + 1, mib} {
			t.Run(fmt.Sprint(name, ", ", size), func(t *testing.T) {
				synctest.Test(t, func(t *testing.T) {
					m := withSmall()
					texts := m.texts.Text("others", 4*usualText)
					_, _ = texts.Take(t.Context(), 4*usualText)
					text := strings.NewReader(sseEvent(int(size)))
					ctx, done := WithMemory(t.Context(), m, "a", toolWeight)
					ends := make(chan error, 1)
					go func() { ends <- tc.read(ctx, text, size) }()
					synctest.Wait()
					if waits := len(ends) == 0; waits != (size > tc.most) {
						t.Errorf("%d bytes wait for the large ones: %t", size, waits)
					}
					if read := size - int64(text.Len()); size > tc.most && read > tc.before {
						t.Errorf("it waits after %d bytes", read)
					}
					texts.Close()
					if err := <-ends; err != nil {
						t.Error(err)
					}
					done()
					allFreeWithSmall(t, m)
				})
			})
		}
	}
}

func TestAKnownLengthKeepsALargeTextOut(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := withSmall()
		texts := m.texts.Text("others", 4*usualText)
		_, _ = texts.Take(t.Context(), 4*usualText)
		var ends []func()
		var arrived atomic.Int32
		for name, read := range map[string]func(ctx context.Context) error{
			"an answer": func(ctx context.Context) error {
				_, err := Read(ctx, &http.Response{Body: io.NopCloser(strings.NewReader(strings.Repeat("x", 300_000))), ContentLength: 300_000}, 10*mib)
				return err
			},
			"an answer of a tool": func(ctx context.Context) error {
				e, arrive := tool(ctx, false, 300_000)
				defer e.Close()
				return arrive(strings.Repeat("x", 300_000))
			},
		} {
			ctx, done := WithMemory(t.Context(), m, "a", toolWeight)
			ends = append(ends, done)
			go func() {
				if err := read(ctx); err != nil {
					t.Errorf("%s: %v", name, err)
				}
				arrived.Add(1)
			}()
		}
		synctest.Wait()
		if arrived.Load() > 0 || !empty(m.small, smallRoom) || !empty(m.begun, begunRoom) {
			t.Error("a text of a known length has taken the place of small ones")
		}
		texts.Close()
		synctest.Wait()
		for _, done := range ends {
			done()
		}
		allFreeWithSmall(t, m)
	})
}

// An answer that has its place among the large ones holds nothing beside it, also while it
// still arrives.
func TestAnAnswerHoldsOnePlace(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m, end := withSmall(), make(chan struct{})
		check := func(when string) {
			t.Helper()
			if synctest.Wait(); !empty(m.small, smallRoom) || !empty(m.begun, begunRoom) {
				t.Errorf("%s: it still holds its begin", when)
			}
		}
		ctx, done := WithMemory(t.Context(), m, "a", toolWeight)
		go func() {
			if _, err := Read(ctx, stalls(300_000, end), 10*mib); err != nil {
				t.Error(err)
			}
		}()
		check("a large answer arrives")
		close(end)
		synctest.Wait()
		done()

		ctx, done = WithMemory(t.Context(), m, "a", toolWeight)
		e, arrive := tool(ctx, false, -1)
		if err := arrive(strings.Repeat("x", 300_000)); err != nil {
			t.Error(err)
		}
		check("a large answer of a tool arrives")
		e.Close()

		one, two := holds(t, m.small, "b", 11*mib+mib/2), holds(t, m.small, "c", 4*mib)
		e, arrive = tool(ctx, false, -1)
		if err := errors.Join(arrive(strings.Repeat("x", small)), e.Whole(ctx)); err != nil || e.inSmall {
			t.Errorf("the work on a small one: %v, in the room for small answers %t", err, e.inSmall)
		}
		one()
		two()
		check("a small answer of a tool whose work is elsewhere")
		e.Close()
		done()
		allFreeWithSmall(t, m)
	})
}

// The rooms for small answers and for begins change where a text holds its bytes, and not how
// many.
func TestATextHoldsWhatHasArrived(t *testing.T) {
	var held []int64
	for _, m := range []*Memory{NewMemory(1), withSmall()} {
		ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
		a := arrival{holder: holderOf(ctx), start: holderOf(ctx).newStart(smallAnswer), text: m.texts.Text("a", usualText)}
		if err := a.read(ctx, response(bytes.NewReader(make([]byte, mib))), 10*mib); err != nil {
			t.Fatal(err)
		}
		held = append(held, a.text.Held())
		a.text.Close()
		done()
		allFree(t, m)
	}
	if held[0] < mib-SmallText || held[1] != held[0] {
		t.Errorf("a text of 1 MiB holds %d, and %d with these rooms", held[0], held[1])
	}

	ctx, done := WithMemory(t.Context(), withSmall(), "a", toolWeight)
	defer done()
	e, arrive := tool(ctx, false, -1)
	defer e.Close()
	if err := arrive(strings.Repeat("x", small)); err != nil {
		t.Fatal(err)
	}
	if err := e.Next(ctx); err != nil || e.start.held() < 2*(small-32<<10) {
		t.Errorf("%d bytes of a tool hold %d with the buffers of their readers, %v", small, e.start.held(), err)
	}
}

// One caller fills the room for small answers as far as it can. Another one still gets the
// texts and the work of two small answers at once there.
func TestOneCallerLeavesRoomForTheSmallAnswersOfOthers(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := withSmall()
		fill := m.small.Share("a")
		for n := int64(mib); fill.Grow(n); n += mib {
		}
		if fill.Held() < smallRoom/2 {
			t.Fatalf("one caller gets %d bytes", fill.Held())
		}
		texts, work := m.texts.Text("others", 4*usualText), holds(t, m.work, "others", m.most)
		_, _ = texts.Take(t.Context(), 4*usualText)
		end, got := make(chan struct{}), make(chan error, 2)
		for range 2 {
			go func() {
				ctx, done := WithMemory(t.Context(), m, "b", chatWeight)
				defer done()
				_, err := Read(ctx, onBounded(ctx, response(strings.NewReader(strings.Repeat("x", small)))), 10*mib)
				got <- err
				<-end
			}()
		}
		synctest.Wait()
		if len(got) != 2 {
			t.Errorf("%d of 2 small answers of another caller have their memory", len(got))
		}
		close(end)
		texts.Close()
		work()
		fill.Close()
		synctest.Wait()
		allFreeWithSmall(t, m)
	})
}

// Many large answers of one caller wait for their places, and there is nothing to borrow.
// The answers of another caller go on, the larger ones too.
func TestTheBeginsOfLargeAnswersKeepNobodyElseWaiting(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m, end := withSmall(), make(chan struct{})
		for range 200 {
			go func() {
				ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
				defer done()
				if _, err := Read(ctx, stalls(2*mib, end), 10*mib); err != nil {
					t.Error(err)
				}
			}()
		}
		synctest.Wait()
		for i := range 20 {
			ctx, done := WithMemory(t.Context(), m, "b", chatWeight)
			call, leave := context.WithTimeout(ctx, time.Minute)
			start := time.Now()
			if _, err := Read(call, onBounded(call, response(bytes.NewReader(make([]byte, []int{small, mib}[i%2])))), 10*mib); err != nil || time.Since(start) > 0 {
				t.Errorf("answer %d: %v after %v", i, err, time.Since(start))
			}
			leave()
			done()
		}
		holds(t, m.begun, "b", begunRoom/4)()
		close(end)
		synctest.Wait()
		allFreeWithSmall(t, m)
	})
}

// A small answer holds what the work on it needs, then what the client still reads. More
// work than that of an ordinary small answer comes from the memory for all.
func TestWhatASmallAnswerHolds(t *testing.T) {
	m := withSmall()
	for name, tc := range map[string]struct {
		text       string
		work, sent int64 // 0: more than a small answer gets
	}{
		"text":         {strings.Repeat("x", small), 5 * small, 2 * small},
		"many entries": {"[" + strings.Repeat("{},", 5_000) + "{}]", 0, 0},
		"larger":       {strings.Repeat("x", smallAnswer+1), 0, 0},
		"of 64 KiB":    {strings.Repeat("x", SmallText), -1, 0},
		"the largest":  {strings.Repeat("x", smallAnswer-1), 5 * (smallAnswer - 1), 2 * (smallAnswer - 1)},
	} {
		ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
		if _, err := Read(ctx, http2(response(strings.NewReader(tc.text))), 10*mib); err != nil {
			t.Fatal(err)
		}
		share := holderOf(ctx).share
		switch {
		case tc.work < 0:
			if share != nil {
				t.Errorf("%s: holds %d", name, share.Held())
			}
		case tc.work == 0:
			if !empty(m.small, smallRoom) || share == nil || share.Held() == 0 {
				t.Errorf("%s: takes the place of small answers", name)
			}
		default:
			if held := share.Held(); held != tc.work || empty(m.small, smallRoom) {
				t.Errorf("%s: holds %d for its work, want %d", name, held, tc.work)
			}
			if Sent(ctx); share.Held() != tc.sent {
				t.Errorf("%s: holds %d while the client reads, want %d", name, share.Held(), tc.sent)
			}
		}
		done()
		allFreeWithSmall(t, m)
	}
}

// When only the work on a small answer finds no room, its text does not wait for a place
// among the large ones.
func TestASmallAnswerThatIsHereWaitsOnlyForItsWork(t *testing.T) {
	for way, read := range ways(small) {
		t.Run(way, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				m := withSmall()
				texts, work := m.texts.Text("others", 4*usualText), holds(t, m.work, "others", m.most)
				last := holds(t, m.work, "more", 10*mib)
				_, _ = texts.Take(t.Context(), 4*usualText)
				one, two := holds(t, m.small, "a", 11*mib+mib/2), holds(t, m.small, "b", 4*mib)
				ctx, done := WithMemory(t.Context(), m, "c", toolWeight)
				ends := make(chan error, 1)
				go func() { ends <- read(ctx) }()
				synctest.Wait()
				if len(ends) > 0 {
					t.Fatal("it did not wait")
				}
				work()
				synctest.Wait()
				if len(ends) == 0 {
					t.Error("it waits for its text, which is here")
				}
				texts.Close()
				if err := <-ends; err != nil {
					t.Error(err)
				}
				last()
				one()
				two()
				done()
				allFreeWithSmall(t, m)
			})
		})
	}
}

// A small event of a tool answer and then a large one: only the first is a small answer.
func TestALargeEventAfterASmallOneOfATool(t *testing.T) {
	for _, large := range []int{smallUnknown + 1, 3 * mib / 2} {
		m := withSmall()
		ctx, done := WithMemory(t.Context(), m, "a", toolWeight)
		e, arrive := tool(ctx, true, -1)
		if err := arrive(sseEvent(small)); err != nil || !e.inSmall || e.share.Held() != 7*small {
			t.Fatalf("the small event: %v, in the room for small answers %t", err, e.inSmall)
		}
		if err := arrive(sseEvent(large)); err != nil || e.inSmall || e.share.Held() != int64(7*large) {
			t.Errorf("the event of %d bytes: %v, in the room for small answers %t", large, err, e.inSmall)
		}
		if !empty(m.small, smallRoom) || !empty(m.begun, begunRoom) {
			t.Errorf("the event of %d bytes holds the place of small answers", large)
		}
		if err := arrive(sseEvent(100) + sseEvent(small)); err != nil || !empty(m.small, smallRoom) {
			t.Errorf("an answer that was large is back: %v", err)
		}
		e.Close()
		done()
		allFreeWithSmall(t, m)
	}
}

// The events of a stream to the client can stay for long, so they get no place of small
// answers.
func TestEventsOfAStreamAreNoSmallAnswers(t *testing.T) {
	m := withSmall()
	ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
	e, read := events(ctx, sse)
	for _, text := range []string{sseEvent(small)[:small/2], sseEvent(small)[small/2:], sseEvent(100), sseEvent(small)} {
		if err := read(text, 32<<10); err != nil || !empty(m.small, smallRoom) || !empty(m.begun, begunRoom) {
			t.Errorf("a stream holds the place of small answers, %v", err)
		}
	}
	e.Close()
	done()
	allFreeWithSmall(t, m)
}

// Nothing stays held when an answer breaks off, or when its call ends while it waits.
func TestASmallAnswerThatBreaksOffHoldsNothing(t *testing.T) {
	broken := errors.New("connection reset")
	for name, size := range map[string]int{"small": 100_000, "large": 400_000} {
		for _, waits := range []bool{false, true} {
			t.Run(name+map[bool]string{true: ", its call ends"}[waits], func(t *testing.T) {
				synctest.Test(t, func(t *testing.T) {
					m := withSmall()
					texts := m.texts.Text("others", 4*usualText)
					if waits {
						_, _ = texts.Take(t.Context(), 4*usualText)
					}
					for _, read := range []func(ctx context.Context, body io.Reader) error{
						func(ctx context.Context, body io.Reader) error {
							_, err := Read(ctx, onBounded(ctx, response(body)), 10*mib)
							return err
						},
						func(ctx context.Context, body io.Reader) error {
							e, arrive := tool(ctx, false, -1)
							defer e.Close()
							for {
								piece := make([]byte, 32<<10)
								n, err := body.Read(piece)
								if err = errors.Join(arrive(string(piece[:n])), err); err != nil {
									return err
								}
							}
						},
					} {
						ctx, done := WithMemory(t.Context(), m, "a", toolWeight)
						call, leave := context.WithTimeout(ctx, time.Minute)
						if err := read(call, io.MultiReader(bytes.NewReader(make([]byte, size)), waitUntil{call, time.Second, broken})); err == nil {
							t.Error("it did not break off")
						}
						if !empty(m.small, smallRoom) || !empty(m.begun, begunRoom) {
							t.Error("it still holds something")
						}
						leave()
						done()
					}
					texts.Close()
					allFreeWithSmall(t, m)
				})
			})
		}
	}
}

// Answers of all sizes and callers, more than there is memory for, all end.
func TestSmallAndLargeAnswersAllEnd(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := withSmall()
		for i := range 150 {
			go func() {
				ctx, done := WithMemory(t.Context(), m, string(rune('a'+i%3)), toolWeight)
				defer done()
				time.Sleep(time.Duration(i%7) * time.Millisecond)
				for _, read := range ways([]int{small, 9 * mib, smallAnswer, 200_000, mib}[i%5]) {
					if err := read(ctx); err != nil {
						t.Error(err)
					}
					time.Sleep(time.Second)
					Sent(ctx)
				}
			}()
		}
		synctest.Wait()
		time.Sleep(24 * time.Hour)
		synctest.Wait()
		allFreeWithSmall(t, m)
	})
}
