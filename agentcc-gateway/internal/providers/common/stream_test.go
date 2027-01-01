package common

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"testing/synctest"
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

// What the provider sends only to keep the connection open is no answer: it does
// not move the timeout on before the first event, and does after it. The headers
// give the first event the whole timeout.
func TestDoStreamWaitsForTheFirstEvent(t *testing.T) {
	const timeout = 300 * time.Millisecond
	for _, tt := range []struct {
		name          string
		headers       time.Duration // the wait for them
		before, after int           // keep-alives, one every 50 ms
		event         string
		ends          bool
	}{
		{"keep-alives only", 0, 100, 0, "", true},
		{"an event in time, then keep-alives", 0, 3, 12, "data: {}\n\n", false},
		{"an event of a form nobody knows", 0, 3, 12, "event: musing\ndata: {\"so\":1}\n\n", false},
		{"slow headers", 200 * time.Millisecond, 4, 0, "data: {}\n\n", false},
	} {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				time.Sleep(tt.headers)
				w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
				keepAlive := func(n int) {
					for i := 0; i < n && r.Context().Err() == nil; i++ {
						_, _ = io.WriteString(w, []string{": waiting\n\n", "event: ping\ndata: {\"type\":\"ping\"}\n\n"}[i%2])
						w.(http.Flusher).Flush()
						time.Sleep(50 * time.Millisecond)
					}
				}
				keepAlive(tt.before)
				_, _ = io.WriteString(w, tt.event)
				w.(http.Flusher).Flush()
				keepAlive(tt.after)
				_, _ = io.WriteString(w, "data: [DONE]\n\n")
			}))
			defer srv.Close()
			began := time.Now()
			body, err := io.ReadAll(openStream(t, t.Context(), srv.URL, timeout).Body)
			if ended := ReadTimedOut(err); ended != tt.ends || ended == strings.Contains(string(body), "[DONE]") {
				t.Errorf("read %q, err %v after %s; want a timeout: %v", body, err, time.Since(began), tt.ends)
			}
		})
	}
}

// Its bytes arrive split anywhere.
func TestFirstEvent(t *testing.T) {
	for raw, want := range map[string]bool{
		": waiting\n\n:\r\n\r\n":                             false,
		"event: ping\ndata: {\"a\":1}\n\n":                   false,
		"event: ping\n\ndata: {\"a\":1}\n\n":                 true, // the name is that of the event before
		"data: {\"type\":\"keepalive\"}\r\n\r\n":             false,
		"event: heartbeat\r\ndata:\r\n\r\nid: 1\nretry: 9\n": false,
		"data: {\"type\":\"message_start\"}\n\n":             true,
		"event: message_start\ndata: {\"type\":\"ping\"}\n":  true,
		": waiting\ndata: [DONE]\n\n":                        true,
		"{\"error\":{}}\n":                                   true,
		"data: " + strings.Repeat("a", maxKeepAliveLine):     true,
	} {
		for _, size := range []int{1, 2, 7, len(raw)} {
			e, got := new(firstEvent), false
			for p := []byte(raw); len(p) > 0 && !got; p = p[min(size, len(p)):] {
				got = e.in(p[:min(size, len(p))])
			}
			if got != want {
				t.Errorf("%.60q in pieces of %d: %v, want %v", raw, size, got, want)
			}
		}
	}
}

type commonRoundTripFunc func(*http.Request) (*http.Response, error)

func (f commonRoundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

// TestDoStreamHonorsExplicitTimeoutAboveClientDefault verifies OME-3829 R2a on a
// deterministic synctest clock (zero real sleeps):
//   - WithExplicitTimeout > client.Timeout raises DoStream startup and idle ceilings.
//   - Without WithExplicitTimeout, shorter client.Timeout still bounds the stream.
//   - Non-streaming client.Do keeps its explicit http.Client.Timeout.
func TestDoStreamHonorsExplicitTimeoutAboveClientDefault(t *testing.T) {
	const (
		clientTimeout = time.Minute
		explicit      = 4 * time.Minute
		pause         = 2 * time.Minute
	)

	t.Run("slow headers past client.Timeout succeed with explicit timeout", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			client := &http.Client{
				Timeout: clientTimeout,
				Transport: commonRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					timer := time.NewTimer(pause)
					select {
					case <-r.Context().Done():
						timer.Stop()
						return nil, r.Context().Err()
					case <-timer.C:
					}
					return &http.Response{
						StatusCode: http.StatusOK,
						Header:     http.Header{"Content-Type": []string{"text/event-stream"}},
						Body:       io.NopCloser(strings.NewReader("data: {\"ok\":true}\n\ndata: [DONE]\n\n")),
						Request:    r,
					}, nil
				}),
			}
			ctx, cancel := models.WithStreamLimit(models.WithExplicitTimeout(context.Background(), explicit), explicit)
			defer cancel()
			req, err := http.NewRequestWithContext(ctx, http.MethodPost, "https://upstream.test/v1/chat/completions", nil)
			if err != nil {
				t.Fatal(err)
			}
			began := time.Now()
			resp, err := DoStream(client, req)
			if err != nil {
				t.Fatalf("DoStream failed after %v: %v", time.Since(began), err)
			}
			defer resp.Body.Close()
			body, err := io.ReadAll(resp.Body)
			if err != nil || !strings.Contains(string(body), "[DONE]") {
				t.Fatalf("read=%q err=%v; want [DONE]", body, err)
			}
			if took := time.Since(began); took != pause {
				t.Errorf("elapsed = %v, want %v", took, pause)
			}
		})
	})

	t.Run("mid-stream thinking pause past client.Timeout succeeds with explicit timeout", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			client := &http.Client{
				Timeout: clientTimeout,
				Transport: commonRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					pr, pw := io.Pipe()
					go func() {
						defer pw.Close()
						_, _ = io.WriteString(pw, "data: {\"type\":\"start\"}\n\n")
						timer := time.NewTimer(pause)
						select {
						case <-r.Context().Done():
							timer.Stop()
							_ = pw.CloseWithError(r.Context().Err())
							return
						case <-timer.C:
						}
						_, _ = io.WriteString(pw, "data: {\"type\":\"done\"}\n\ndata: [DONE]\n\n")
					}()
					return &http.Response{
						StatusCode: http.StatusOK,
						Header:     http.Header{"Content-Type": []string{"text/event-stream"}},
						Body:       pr,
						Request:    r,
					}, nil
				}),
			}
			ctx, cancel := models.WithStreamLimit(models.WithExplicitTimeout(context.Background(), explicit), explicit)
			defer cancel()
			models.StreamStarted(ctx)
			req, err := http.NewRequestWithContext(ctx, http.MethodPost, "https://upstream.test/v1/chat/completions", nil)
			if err != nil {
				t.Fatal(err)
			}
			began := time.Now()
			resp, err := DoStream(client, req)
			if err != nil {
				t.Fatalf("DoStream failed: %v", err)
			}
			defer resp.Body.Close()
			body, err := io.ReadAll(resp.Body)
			if err != nil || !strings.Contains(string(body), "[DONE]") {
				t.Fatalf("read=%q err=%v after %v; want [DONE]", body, err, time.Since(began))
			}
			if took := time.Since(began); took != pause {
				t.Errorf("elapsed = %v, want %v", took, pause)
			}
		})
	})

	t.Run("without explicit timeout shorter client.Timeout still bounds stream", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			client := &http.Client{
				Timeout: clientTimeout,
				Transport: commonRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					timer := time.NewTimer(pause)
					select {
					case <-r.Context().Done():
						timer.Stop()
						return nil, r.Context().Err()
					case <-timer.C:
					}
					return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader("")), Request: r}, nil
				}),
			}
			ctx, cancel := models.WithStreamLimit(context.Background(), explicit)
			defer cancel()
			req, err := http.NewRequestWithContext(ctx, http.MethodPost, "https://upstream.test/v1/chat/completions", nil)
			if err != nil {
				t.Fatal(err)
			}
			began := time.Now()
			_, err = DoStream(client, req)
			if !TimedOut(ctx, err) {
				t.Fatalf("err = %v, want timeout at client.Timeout", err)
			}
			if took := time.Since(began); took != clientTimeout {
				t.Errorf("elapsed = %v, want %v", took, clientTimeout)
			}
		})
	})

	t.Run("non-streaming client.Do keeps explicit client.Timeout", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			client := &http.Client{
				Timeout: clientTimeout,
				Transport: commonRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					timer := time.NewTimer(pause)
					select {
					case <-r.Context().Done():
						timer.Stop()
						return nil, r.Context().Err()
					case <-timer.C:
					}
					return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader("{}")), Request: r}, nil
				}),
			}
			ctx := models.WithExplicitTimeout(context.Background(), explicit)
			req, err := http.NewRequestWithContext(ctx, http.MethodPost, "https://upstream.test/v1/chat/completions", nil)
			if err != nil {
				t.Fatal(err)
			}
			began := time.Now()
			_, err = client.Do(req)
			if !TimedOut(ctx, err) {
				t.Fatalf("non-streaming err = %v, want timeout at client.Timeout", err)
			}
			if took := time.Since(began); took != clientTimeout {
				t.Errorf("elapsed = %v, want %v", took, clientTimeout)
			}
		})
	})
}
