package answer

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"
)

func TestProviderDoneClockExcludesDecodeTurnWait(t *testing.T) {
	baseCtx, cancel := context.WithTimeout(context.Background(), 40*time.Millisecond)
	defer cancel()

	started := time.Now()
	ctx, doneAt := WithProviderDoneClock(baseCtx)
	ctx = WithTurns(ctx, func(size int) func() {
		time.Sleep(60 * time.Millisecond)
		return func() {}
	})

	largeBody := `{"text":"` + strings.Repeat("b", 80<<10) + `"}`
	if _, err := Read(ctx, &http.Response{Body: io.NopCloser(strings.NewReader(largeBody)), ContentLength: -1}, 1<<20); err != nil {
		t.Fatalf("Read: %v", err)
	}
	ts, ok := doneAt()
	if !ok {
		t.Fatal("expected provider completion timestamp to be recorded")
	}
	if !ProviderFinishedInTime(ctx) {
		t.Fatal("expected ProviderFinishedInTime to be true when Read finished before deadline")
	}
	if ts.Sub(started) >= 40*time.Millisecond {
		t.Fatalf("provider latency %v included decode-turn wait", ts.Sub(started))
	}
}
