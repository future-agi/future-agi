package admission

import (
	"bytes"
	"context"
	"io"
	"net/http"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
)

// An answer that is here in full and waits for memory keeps no other call from the
// provider. Its slot is given back once.
func TestAnAnswerThatWaitsForMemoryHoldsNoSlot(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		l := New("answer-memory", 1, time.Second)
		defer l.Close()
		memory := answer.NewMemory(1)
		read := func(ctx context.Context, size int) {
			t.Helper()
			if err := l.Acquire(ctx); err != nil {
				t.Error(err)
				return
			}
			defer l.Release(ctx)
			if _, err := answer.Read(ctx, &http.Response{Body: io.NopCloser(bytes.NewReader(make([]byte, size))), ContentLength: -1}, 10<<20); err != nil {
				t.Error(err)
			}
		}
		first, endFirst := answer.WithMemory(t.Context(), memory, "a", answer.Weight{Work: 7, Sent: 7})
		read(first, 10<<20)
		time.AfterFunc(time.Minute, endFirst)

		second, endSecond := answer.WithMemory(t.Context(), memory, "a", answer.Weight{Work: 7, Sent: 7})
		defer endSecond()
		ended := make(chan struct{})
		start := time.Now()
		go func() { read(second, 3<<20); close(ended) }()
		synctest.Wait()
		if n := l.InFlight(); n != 0 {
			t.Fatalf("the answer waits, and %d slots are taken", n)
		}

		third, endThird := answer.WithMemory(t.Context(), memory, "b", answer.Weight{Work: 7, Sent: 7})
		defer endThird()
		if err := l.Acquire(third); err != nil {
			t.Fatal(err)
		}
		<-ended
		if waited := time.Since(start); waited != time.Minute {
			t.Errorf("the second answer waited %v", waited)
		}
		if n := l.InFlight(); n != 1 {
			t.Errorf("%d slots are taken beside the third call, which holds one", n)
		}
		l.Release(third)
		if n := l.InFlight(); n != 0 {
			t.Errorf("%d slots are taken at the end", n)
		}
	})
}
