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
	const timeLimit = 300 * time.Millisecond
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
	start := time.Now()
	probeRequest(t, gateway, "primary", "", false)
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
