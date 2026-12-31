package server

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"runtime/debug"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// signalReader closes begun at its first Read and gives nothing until end is closed.
type signalReader struct {
	begun, end chan struct{}
	once       sync.Once
}

func (r *signalReader) Read([]byte) (int, error) {
	r.once.Do(func() { close(r.begun) })
	<-r.end
	return 0, io.EOF
}

// fillTexts takes all the memory of m for texts that arrive, until free is called.
func fillTexts(t *testing.T, m *answer.Memory) (free func()) {
	t.Helper()
	ctx, done := answer.WithMemory(context.Background(), m, "others", answer.Weight{Work: 5, Sent: 2})
	body := &signalReader{begun: make(chan struct{}), end: make(chan struct{})}
	ended := make(chan struct{})
	go func() {
		defer close(ended)
		_, _ = answer.Read(ctx, &http.Response{Body: io.NopCloser(body), ContentLength: 41 << 20}, 41<<20)
	}()
	select {
	case <-body.begun:
	case <-time.After(10 * time.Second):
		t.Fatal("something holds memory for a text")
	}
	return sync.OnceFunc(func() { close(body.end); <-ended; done() })
}

// newBatch opens a small batch.
func newBatch(t *testing.T, bodies *middleware.BodyBudget) *middleware.BatchRoom {
	t.Helper()
	room, refusal := bodies.RoomForBatch(t.Context(), auth.Identity{OrgID: "batches"}, middleware.NoChecks, []middleware.BatchItemSize{middleware.SizeOfBatchItem([]byte(`{}`))}, 1)
	if refusal != nil {
		t.Fatal(refusal)
	}
	return room
}

// keepResults opens a batch whose results fill the part of batches, half of whole.
func keepResults(t *testing.T, bodies *middleware.BodyBudget, whole int64) *middleware.BatchRoom {
	t.Helper()
	room := newBatch(t, bodies)
	room.Keep(5 * whole)
	return room
}

// fillWork takes all the memory of m for the work on answers that one caller can get.
func fillWork(t *testing.T, m *answer.Memory) (free func()) {
	t.Helper()
	ctx, done := answer.WithMemory(context.Background(), m, "others", answer.Weight{Work: 1 << 20, Sent: 1 << 20})
	read := make(chan struct{})
	go func() {
		defer close(read)
		_, _ = answer.Read(ctx, &http.Response{Body: io.NopCloser(strings.NewReader(largeAnswer)), ContentLength: int64(len(largeAnswer))}, 1<<20)
	}()
	select {
	case <-read:
	case <-time.After(10 * time.Second):
		t.Fatal("something holds memory for its work")
	}
	return done
}

// A call that ends because the gateway let its answer wait says nothing about the
// provider. A provider that hangs still opens its circuit.
func TestAWaitForMemoryIsNoFailureOfTheProvider(t *testing.T) {
	// It also bounds the time for an answer to arrive, which a busy machine needs some of.
	const timeLimit = time.Second
	var hangs atomic.Bool
	var size atomic.Int64
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		if hangs.Load() {
			<-r.Context().Done()
			return
		}
		fmt.Fprint(w, `{"id":"c","object":"chat.completion","model":"primary","choices":[{"index":0,"message":{"role":"assistant","content":"`)
		w.(http.Flusher).Flush() // its length is not known
		fmt.Fprint(w, strings.Repeat("a", int(size.Load())), `"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
	}))
	t.Cleanup(upstream.Close)

	cfg := probeConfig(upstream.URL)
	cfg.Routing.CircuitBreaker.FailureThreshold, cfg.Routing.CircuitBreaker.SuccessThreshold = 2, 1
	cfg.Server.DefaultRequestTimeout = timeLimit
	srv, _ := newProbeServer(t, cfg, nil)
	memory := answer.NewMemory(1)
	gateway := httptest.NewServer(answersTakeMemory(memory)(srv.httpServer.Handler))
	t.Cleanup(gateway.Close)
	monitor := srv.handlers.healthMonitor
	circuit := monitor.CircuitBreakerRegistry().Get("probe")
	call := func(status int) {
		t.Helper()
		if got, body := probeRequest(t, gateway, "primary", "", false); got != status {
			t.Fatalf("status %d, want %d: %.300s", got, status, body)
		}
	}
	state := func(want routing.CircuitState) {
		t.Helper()
		if got := circuit.State(); got != want {
			t.Fatalf("the circuit is %v, want %v", got, want)
		}
	}

	size.Store(300_000)
	free := fillTexts(t, memory)
	defer func() { free() }()
	for range 4 {
		call(http.StatusGatewayTimeout)
	}
	state(routing.StateClosed)
	if got := monitor.GetHealth("probe"); got.ErrorCount != 0 {
		t.Errorf("%d errors of the provider", got.ErrorCount)
	}
	free()
	call(http.StatusOK)

	hangs.Store(true)
	for range 2 {
		call(http.StatusGatewayTimeout)
	}
	state(routing.StateOpen)

	hangs.Store(false)
	free = fillTexts(t, memory)
	for range 3 { // the only probe is free again each time
		time.Sleep(2 * cfg.Routing.CircuitBreaker.Cooldown)
		call(http.StatusGatewayTimeout)
		state(routing.StateHalfOpen)
	}
	free()

	// The answer is here in full, and the time of the call ends while it waits.
	size.Store(2_300_000)
	leave := fillWork(t, memory)
	defer leave()
	time.AfterFunc(3*timeLimit, leave)
	// The client of probeRequest gives up after 3 s, which is short for this answer.
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"primary","messages":[{"role":"user","content":"probe"}]}`))
	r.Header.Set("Content-Type", "application/json")
	start := time.Now()
	gateway.Config.Handler.ServeHTTP(httptest.NewRecorder(), r)
	if took := time.Since(start); took < 2*timeLimit {
		t.Fatalf("the answer did not wait: %v", took)
	}
	state(routing.StateClosed)
	if got := monitor.GetHealth("probe"); got.LatencyEWMAMs >= timeLimit.Milliseconds() {
		t.Errorf("the wait counts as time of the provider: %d ms", got.LatencyEWMAMs)
	}
	fillWork(t, memory)() // nothing is held
	fillTexts(t, memory)()
}

// A small answer goes on while the memory for the texts of all others is full.
func TestSmallAnswersHaveMemoryOfTheirOwn(t *testing.T) {
	defer debug.SetMemoryLimit(debug.SetMemoryLimit(819 << 20))
	memory := newAnswerMemory(config.DefaultConfig(), nil)
	free := fillTexts(t, memory)
	defer free()
	for size, waits := range map[int]bool{200_000: false, 1 << 20: true} {
		ctx, done := answer.WithMemory(t.Context(), memory, "others", answerWeight("/v1/chat/completions"))
		call, leave := context.WithTimeout(ctx, time.Second)
		_, err := answer.Read(call, &http.Response{Body: io.NopCloser(bytes.NewReader(make([]byte, size))), ContentLength: int64(size)}, 10<<20)
		if answer.HasWaited(err) != waits || (err != nil) != waits {
			t.Errorf("an answer of %d bytes waits: %v, want %t", size, err, waits)
		}
		leave()
		done()
	}
}

// Answers use the memory for bodies while no body needs it, and give it back.
func TestAnswersBorrowWhatNoBodyNeeds(t *testing.T) {
	defer debug.SetMemoryLimit(debug.SetMemoryLimit(819 << 20))
	cfg := config.DefaultConfig()
	budget := func() *middleware.BodyBudget {
		return middleware.NewBodyBudget(config.DefaultMaxInFlightBodyBytes(0), 0, 0, 0)
	}
	// sent is how many of 40 slow clients get their answer when none of them ends.
	sent := func(t *testing.T, memory *answer.Memory) (n int) {
		synctest.Test(t, func(t *testing.T) {
			var got atomic.Int32
			end := make(chan struct{})
			for range 40 {
				go func() {
					ctx, done := answer.WithMemory(t.Context(), memory, "slow", answerWeight("/v1/chat/completions"))
					defer done()
					if _, err := answer.Read(ctx, &http.Response{Body: io.NopCloser(bytes.NewReader(make([]byte, 5<<20))), ContentLength: -1}, 10<<20); err != nil {
						t.Error(err)
					}
					answer.Sent(ctx)
					got.Add(1)
					<-end
				}()
			}
			synctest.Wait()
			n = int(got.Load())
			close(end)
			synctest.Wait()
		})
		return n
	}

	bodies := budget()
	alone, with := sent(t, newAnswerMemory(cfg, nil)), sent(t, newAnswerMemory(cfg, bodies))
	if alone == 0 || alone == 40 || with < alone+4 {
		t.Errorf("%d slow clients have their answer without a loan, %d with one", alone, with)
	}
	if again := sent(t, newAnswerMemory(cfg, bodies)); again != with {
		t.Errorf("%d slow clients have their answer the second time, %d the first: something is still lent", again, with)
	}
}

// deadlineWriter notes the write deadline of its request.
type deadlineWriter struct {
	*httptest.ResponseRecorder
	end atomic.Pointer[time.Time]
}

func (w *deadlineWriter) SetWriteDeadline(end time.Time) error { w.end.Store(&end); return nil }

// The client still gets an answer that was here in time and then waited for memory.
func TestTheClientGetsAnAnswerThatWaited(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const limit, wait = 5 * time.Second, time.Minute
		memory := answer.NewMemory(1)
		free := fillWork(t, memory)
		w, start := &deadlineWriter{ResponseRecorder: httptest.NewRecorder()}, time.Now()
		time.AfterFunc(wait, func() {
			if !w.end.Load().IsZero() {
				t.Error("the time to write ends while the answer waits")
			}
			free()
		})
		handler := middleware.Timeout(limit)(answersTakeMemory(memory)(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
			if _, err := answer.Read(r.Context(), &http.Response{Body: io.NopCloser(bytes.NewReader(make([]byte, 5<<20))), ContentLength: -1}, 10<<20); err != nil {
				t.Error(err)
			}
		})))
		handler.ServeHTTP(w, httptest.NewRequestWithContext(t.Context(), http.MethodPost, "/v1/chat/completions", nil))
		if took := time.Since(start); took != wait || w.end.Load().Sub(start) <= limit+wait {
			t.Errorf("the answer came after %v, and it can be written until %v", took, w.end.Load().Sub(start))
		}
	})
}

// Memory comes back in many ways. After each of them the one that waits for it goes on at
// once, and not when something else happens.
func TestNobodyWaitsForMemoryThatIsFree(t *testing.T) {
	defer debug.SetMemoryLimit(debug.SetMemoryLimit(819 << 20))
	cfg, whole := config.DefaultConfig(), config.DefaultMaxInFlightBodyBytes(0)
	const step = 5 * time.Second // a body waits longer than that for a loan

	// hold sends a body of size bytes, which its request holds until ctx or the request ends.
	hold := func(ctx context.Context, bodies *middleware.BodyBudget, size int64) (got chan struct{}, end func()) {
		got, over := make(chan struct{}), make(chan struct{})
		handler := bodies.Limit(0)(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { close(got); <-over }))
		r := httptest.NewRequestWithContext(ctx, http.MethodPost, "/v1/chat/completions", http.NoBody)
		r.Body, r.ContentLength = io.NopCloser(strings.NewReader("")), size
		go handler.ServeHTTP(httptest.NewRecorder(), r)
		synctest.Wait()
		return got, sync.OnceFunc(func() { close(over) })
	}
	// read reads an answer of size bytes for a caller that holds nothing.
	read := func(t *testing.T, memory *answer.Memory, size int64) (got chan struct{}) {
		got = make(chan struct{})
		go func() {
			defer close(got)
			ctx, done := answer.WithMemory(t.Context(), memory, "waits", answer.Weight{Work: 5, Sent: 2})
			defer done()
			if _, err := answer.Read(ctx, &http.Response{Body: io.NopCloser(bytes.NewReader(make([]byte, size))), ContentLength: size}, size+1); err != nil {
				t.Error(err)
			}
		}()
		return got
	}
	for name, prepare := range map[string]func(t *testing.T, memory *answer.Memory, bodies *middleware.BodyBudget) (waits chan struct{}, comesBack, end func()){
		"an answer ends": func(t *testing.T, memory *answer.Memory, bodies *middleware.BodyBudget) (chan struct{}, func(), func()) {
			free := fillWork(t, memory)
			return read(t, memory, 15<<20), free, func() {}
		},
		"an answer is encoded": func(t *testing.T, memory *answer.Memory, bodies *middleware.BodyBudget) (chan struct{}, func(), func()) {
			ctx, done := answer.WithMemory(t.Context(), memory, "others", answer.Weight{Work: 1 << 20, Sent: 1})
			if _, err := answer.Read(ctx, &http.Response{Body: io.NopCloser(strings.NewReader(largeAnswer)), ContentLength: -1}, 1<<20); err != nil {
				t.Error(err)
			}
			return read(t, memory, 15<<20), func() { answer.Sent(ctx) }, done
		},
		"a text has arrived": func(t *testing.T, memory *answer.Memory, bodies *middleware.BodyBudget) (chan struct{}, func(), func()) {
			_, end := hold(t.Context(), bodies, whole) // no loan
			free := fillTexts(t, memory)
			return read(t, memory, 1<<20), free, end
		},
		"a body ends": func(t *testing.T, memory *answer.Memory, bodies *middleware.BodyBudget) (chan struct{}, func(), func()) {
			_, end := hold(t.Context(), bodies, whole)
			free := fillTexts(t, memory)
			return read(t, memory, 1<<20), end, free
		},
		"a caller leaves whose body waits": func(t *testing.T, memory *answer.Memory, bodies *middleware.BodyBudget) (chan struct{}, func(), func()) {
			_, end := hold(t.Context(), bodies, whole/2)
			ctx, leave := context.WithCancel(t.Context())
			_, endOther := hold(ctx, bodies, whole)
			free := fillTexts(t, memory)
			return read(t, memory, 1<<20), leave, func() { free(); end(); endOther() }
		},
		"the bodies get their loan back": func(t *testing.T, memory *answer.Memory, bodies *middleware.BodyBudget) (chan struct{}, func(), func()) {
			var texts []func()
			for range 3 {
				texts = append(texts, fillTexts(t, memory))
			}
			got, end := hold(t.Context(), bodies, whole)
			return got, func() {
				for _, free := range texts {
					free()
				}
			}, end
		},
		"the results of a batch are gone": func(t *testing.T, memory *answer.Memory, bodies *middleware.BodyBudget) (chan struct{}, func(), func()) {
			results := keepResults(t, bodies, whole)
			_, end := hold(t.Context(), bodies, whole/2)
			free := fillTexts(t, memory)
			return read(t, memory, 1<<20), results.Forget, func() { free(); end() }
		},
		"results go for a new batch": func(t *testing.T, memory *answer.Memory, bodies *middleware.BodyBudget) (chan struct{}, func(), func()) {
			results, removed := keepResults(t, bodies, whole), false
			results.GiveBack()
			results.WasRead(true, func() { removed = true })
			time.Sleep(2 * time.Minute)
			_, end := hold(t.Context(), bodies, whole/2)
			free := fillTexts(t, memory)
			return read(t, memory, 1<<20), func() {
				if newBatch(t, bodies); !removed {
					t.Error("the results are still there")
				}
			}, func() { free(); end() }
		},
		"another loan is returned": func(t *testing.T, memory *answer.Memory, bodies *middleware.BodyBudget) (chan struct{}, func(), func()) {
			ctx, done := answer.WithMemory(t.Context(), memory, "slow", answer.Weight{Work: 1 << 20, Sent: 1 << 20})
			if _, err := answer.Read(ctx, &http.Response{Body: io.NopCloser(strings.NewReader(largeAnswer)), ContentLength: -1}, 1<<20); err != nil {
				t.Error(err)
			}
			answer.Sent(ctx)
			end := make(chan struct{})
			for range 12 { // more than the loan for texts has
				go func() {
					ctx, done := answer.WithMemory(t.Context(), memory, "others", answer.Weight{Work: 5, Sent: 2})
					defer done()
					body := &signalReader{begun: make(chan struct{}), end: end}
					_, _ = answer.Read(ctx, &http.Response{Body: io.NopCloser(body), ContentLength: 30 << 20}, 30<<20)
				}()
			}
			synctest.Wait()
			return read(t, memory, 15<<20), func() { close(end) }, done
		},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				bodies := middleware.NewBodyBudget(whole, 0, 0, 0)
				bodies.ResultsMayUse(0, 0, 1<<40, 0)
				waits, comesBack, end := prepare(t, newAnswerMemory(cfg, bodies), bodies)
				defer func() { end(); synctest.Wait() }()
				time.Sleep(step)
				synctest.Wait()
				select {
				case <-waits:
					t.Fatal("it did not wait")
				default:
				}
				comesBack()
				synctest.Wait()
				select {
				case <-waits:
				default:
					t.Error("it still waits")
				}
			})
		})
	}
}
