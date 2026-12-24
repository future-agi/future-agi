package common

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// streamServer sends words pieces, one every gap, then nothing for silence.
func streamServer(t *testing.T, words int, gap, silence time.Duration) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		for range words {
			_, _ = io.WriteString(w, "word ")
			w.(http.Flusher).Flush()
			time.Sleep(gap)
		}
		select {
		case <-r.Context().Done():
		case <-time.After(silence):
		}
	}))
	t.Cleanup(srv.Close)
	return srv
}

func openStream(t *testing.T, ctx context.Context, url string, timeout time.Duration) *http.Response {
	t.Helper()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, nil)
	if err != nil {
		t.Fatal(err)
	}
	resp, err := DoStream(&http.Client{Timeout: timeout}, req)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { resp.Body.Close() })
	return resp
}

func TestDoStreamKeepsAnAnswerThatStillArrives(t *testing.T) {
	srv := streamServer(t, 12, 50*time.Millisecond, 0)
	body, err := io.ReadAll(openStream(t, t.Context(), srv.URL, 250*time.Millisecond).Body)
	if err != nil || strings.Count(string(body), "word") != 12 {
		t.Fatalf("read %q, err %v; want all 12 words after more than twice the timeout", body, err)
	}
}

func TestDoStreamEndsASilentAnswerAsATimeout(t *testing.T) {
	srv := streamServer(t, 2, 10*time.Millisecond, time.Minute)
	began := time.Now()
	body, err := io.ReadAll(openStream(t, t.Context(), srv.URL, 200*time.Millisecond).Body)
	if !ReadTimedOut(err) || strings.Count(string(body), "word") != 2 {
		t.Fatalf("read %q, err %v; want the two words and a timeout", body, err)
	}
	if took := time.Since(began); took < 200*time.Millisecond || took > 5*time.Second {
		t.Fatalf("ended after %s, want about 200ms", took)
	}
}

func TestDoStreamBoundsTheWaitForTheAnswer(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) { <-r.Context().Done() }))
	defer srv.Close()
	req, _ := http.NewRequestWithContext(t.Context(), http.MethodPost, srv.URL, nil)
	_, err := DoStream(&http.Client{Timeout: 100 * time.Millisecond}, req)
	if !TimedOut(t.Context(), err) {
		t.Fatalf("err = %v, want a timeout", err)
	}
}

// A client that reads slowly is not a provider that says nothing.
func TestDoStreamDoesNotCountTheReadersOwnTime(t *testing.T) {
	srv := streamServer(t, 2, 10*time.Millisecond, 0)
	resp := openStream(t, t.Context(), srv.URL, 100*time.Millisecond)
	buf := make([]byte, 5)
	for range 2 {
		if _, err := io.ReadFull(resp.Body, buf); err != nil {
			t.Fatalf("read after a pause of the reader: %v", err)
		}
		time.Sleep(300 * time.Millisecond)
	}
}

func TestDoStreamEndsWithTheCallersContext(t *testing.T) {
	srv := streamServer(t, 1, 0, time.Minute)
	ctx, cancel := context.WithCancel(t.Context())
	resp := openStream(t, ctx, srv.URL, time.Minute)
	time.AfterFunc(50*time.Millisecond, cancel)
	if _, err := io.ReadAll(resp.Body); !errors.Is(err, context.Canceled) {
		t.Fatalf("err = %v, want the caller's cancel", err)
	}
}

// The request's own limit is moved on by what the provider sends, through the
// adapter's.
func TestDoStreamMovesTheRequestsLimitOn(t *testing.T) {
	srv := streamServer(t, 12, 50*time.Millisecond, time.Minute)
	ctx, cancel := models.WithStreamLimit(t.Context(), 250*time.Millisecond)
	defer cancel()
	resp := openStream(t, ctx, srv.URL, time.Minute)
	models.StreamStarted(ctx)
	body, err := io.ReadAll(resp.Body)
	if strings.Count(string(body), "word") != 12 || !ReadTimedOut(err) || ctx.Err() != context.DeadlineExceeded {
		t.Fatalf("read %q, err %v, request ended with %v; want 12 words, then a timeout", body, err, ctx.Err())
	}
}
