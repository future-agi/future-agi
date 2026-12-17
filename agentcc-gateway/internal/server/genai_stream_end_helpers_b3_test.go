package server

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// The public TestClosedStreamError, on genaiClosedStreamError.
func TestB3GenAIClosedStreamError(t *testing.T) {
	live := context.Background()
	expired, cancelExpired := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancelExpired()
	gone, cancelGone := context.WithCancel(context.Background())
	cancelGone()

	closedWith := func(err error) <-chan error {
		ch := make(chan error, 1)
		if err != nil {
			ch <- err
		}
		close(ch)
		return ch
	}

	cases := []struct {
		name         string
		ctx          context.Context
		errCh        <-chan error
		wantFinished bool
		wantStatus   int
	}{
		{"closed cleanly", live, closedWith(nil), true, 0},
		{"provider error waiting", live, closedWith(models.ErrGatewayTimeout("stream read timed out")), false, http.StatusGatewayTimeout},
		{"plain error waiting", live, closedWith(errors.New("connection reset")), false, http.StatusBadGateway},
		{"deadline, no error", expired, closedWith(nil), false, http.StatusGatewayTimeout},
		{"client left", gone, closedWith(nil), false, 0},
		{"still open", live, make(chan error), true, 0},
		{"nil channel", live, nil, true, 0},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			apiErr, finished := genaiClosedStreamError(tc.ctx, tc.ctx, rc, tc.errCh)
			if finished != tc.wantFinished {
				t.Errorf("finished = %v, want %v", finished, tc.wantFinished)
			}
			status := 0
			if apiErr != nil {
				status = apiErr.Status
			}
			if status != tc.wantStatus {
				t.Errorf("error status = %d (%v), want %d", status, apiErr, tc.wantStatus)
			}
		})
	}
}

// The public TestStreamEndError, on genaiStreamEndError.
func TestB3GenAIStreamEndError(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()

	gone, cancel := context.WithCancel(context.Background())
	cancel()
	if got := genaiStreamEndError(gone, gone, rc, context.Canceled); got != nil {
		t.Errorf("client left: got %v, want nil", got)
	}

	late, cancelLate := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancelLate()
	if got := genaiStreamEndError(late, late, rc, io.ErrUnexpectedEOF); got == nil || got.Status != http.StatusGatewayTimeout {
		t.Errorf("deadline passed: got %v, want a 504", got)
	}
	// The upstream call's own deadline (streamCutError) is a cut too.
	if got := genaiStreamEndError(context.Background(), late, rc, io.ErrUnexpectedEOF); got == nil || got.Status != http.StatusGatewayTimeout {
		t.Errorf("upstream call's deadline passed: got %v, want a 504", got)
	}

	live := context.Background()
	if got := genaiStreamEndError(live, live, rc, io.ErrUnexpectedEOF); got == nil || got.Status != http.StatusBadGateway {
		t.Errorf("upstream cut: got %v, want a 502", got)
	}
	if got := genaiStreamEndError(live, live, rc, fmt.Errorf("read: %w", context.DeadlineExceeded)); got == nil || got.Status != http.StatusGatewayTimeout {
		t.Errorf("provider ceiling: got %v, want a 504", got)
	}
	if got := genaiStreamEndError(live, live, rc, streaming.ErrEventTooLarge); got == nil || got.Status != http.StatusBadGateway {
		t.Errorf("event over the bound: got %v, want a 502", got)
	}
}

// The public TestUpstreamStreamError's GenAI case (genaiStreamError then
// upstreamStreamError), on genaiUpstreamStreamError.
func TestB3GenAIUpstreamStreamError(t *testing.T) {
	for raw, want := range map[string]string{
		"data: {\"error\":{\"code\":500,\"message\":\"backend exploded\",\"status\":\"INTERNAL\"}}\n\n": "backend exploded",
		"data: {\"error\":{\"code\":500}}\n\n":                                                          "upstream reported an error in the stream",
	} {
		got := genaiUpstreamStreamError([]byte(raw))
		if got == nil || got.Status != http.StatusBadGateway || got.Message != want {
			t.Errorf("%q: got %v, want 502 %q", raw, got, want)
		}
	}
	for _, raw := range []string{
		"data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hi\"}]}}]}\n\n",
		// A chunk whose text mentions an error is a chunk.
		"data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"\\\"error\\\"\"}]}}]}\n\n",
		": keep-alive\n\n",
	} {
		if got := genaiUpstreamStreamError([]byte(raw)); got != nil {
			t.Errorf("%q: got %v, want nil (not an error chunk)", raw, got)
		}
	}
}

// The holder releases each chunk when the next arrives, keeps comments in
// order behind the held one, and adds the metadata only to the last chunk.
func TestB3GenAILastEventHolder(t *testing.T) {
	next := func(raw string) streaming.Event {
		ev, _ := streaming.NewEventReader(strings.NewReader(raw)).Next()
		return ev
	}
	first := "data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"a\"}]}}]}\n\n"
	comment := ": ping\n\n"
	last := "data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"b\"}]}}]}\n\n"

	h := &genaiLastEventHolder{}
	if out := h.push(next(first)); len(out) != 0 {
		t.Fatalf("first chunk sent before the next arrived: %q", out)
	}
	if out := h.push(next(comment)); len(out) != 0 {
		t.Fatalf("comment sent ahead of the held chunk: %q", out)
	}
	if out := string(h.push(next(last))); out != first+comment {
		t.Fatalf("second push released %q, want the first chunk then the comment", out)
	}
	out := h.flush(&models.AgentccStreamMetadata{Cost: 0.0045, LatencyMs: 7})
	want := "data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"b\"}]}}],\"agentcc_metadata\":{\"cost\":0.0045,\"latency_ms\":7}}\n\n"
	if string(out) != want {
		t.Errorf("flush = %q, want %q", out, want)
	}
	if out := h.flush(nil); len(out) != 0 {
		t.Errorf("second flush = %q, want nothing", out)
	}

	h.push(next(first))
	if out := h.flush(nil); !bytes.Equal(out, []byte(first)) {
		t.Errorf("flush without metadata = %q, want the chunk as it came", out)
	}

	var none *genaiLastEventHolder
	if out := none.push(next(first)); string(out) != first {
		t.Errorf("nil holder push = %q, want the chunk as it came", out)
	}
	if out := none.flush(&models.AgentccStreamMetadata{}); out != nil {
		t.Errorf("nil holder flush = %q, want nil", out)
	}
}
