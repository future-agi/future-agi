package answer

import (
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/http/httptrace"
	"testing"
	"time"
)

// call reads one answer and says whether its connection was used before.
func call(t *testing.T, c *http.Client, url string) (reused bool, major int) {
	t.Helper()
	trace := &httptrace.ClientTrace{GotConn: func(got httptrace.GotConnInfo) { reused = got.Reused }}
	req, err := http.NewRequestWithContext(httptrace.WithClientTrace(t.Context(), trace), http.MethodGet, url, nil)
	if err != nil {
		t.Fatal(err)
	}
	resp, err := c.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if _, err := io.Copy(io.Discard, resp.Body); err != nil {
		t.Fatal(err)
	}
	return reused, resp.ProtoMajor
}

func TestNearKeepsTheTraceOfTheCaller(t *testing.T) {
	s := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	defer s.Close()
	c := s.Client()
	c.Transport = Near(c.Transport)
	seen := 0
	trace := &httptrace.ClientTrace{GotConn: func(httptrace.GotConnInfo) { seen++ }}
	req, err := http.NewRequestWithContext(httptrace.WithClientTrace(t.Context(), trace), http.MethodGet, s.URL, nil)
	if err != nil {
		t.Fatal(err)
	}
	resp, err := c.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	for range 3 {
		call(t, c, s.URL)
	}
	if seen != 1 {
		t.Errorf("the trace of one call saw %d connections", seen)
	}
}

func TestNearClosesIdleConnections(t *testing.T) {
	s := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	defer s.Close()
	c := s.Client()
	c.Transport = Near(c.Transport)
	call(t, c, s.URL)
	if reused, _ := call(t, c, s.URL); !reused {
		t.Fatal("the second call opened a connection")
	}
	c.CloseIdleConnections()
	if reused, _ := call(t, c, s.URL); reused {
		t.Error("an idle connection stayed open")
	}
}

// http.Client ends a call in another way when its transport is not an *http.Transport.
func TestNearKeepsTheEndOfACall(t *testing.T) {
	over := make(chan struct{})
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/body" {
			w.WriteHeader(http.StatusOK)
			w.(http.Flusher).Flush()
		}
		select {
		case <-over:
		case <-time.After(5 * time.Second): // the call did not end
		}
	}))
	defer s.Close()
	defer close(over)
	for _, path := range []string{"/headers", "/body"} {
		for _, canceled := range []bool{false, true} {
			c := *s.Client()
			c.Transport = Near(c.Transport)
			ctx, cancel := context.WithCancel(t.Context())
			if canceled {
				time.AfterFunc(50*time.Millisecond, cancel)
			} else {
				c.Timeout = 50 * time.Millisecond
			}
			req, err := http.NewRequestWithContext(ctx, http.MethodGet, s.URL+path, nil)
			if err != nil {
				t.Fatal(err)
			}
			resp, err := c.Do(req)
			if err == nil {
				_, err = io.ReadAll(resp.Body)
				_ = resp.Body.Close()
			}
			var timeout net.Error
			if canceled && !errors.Is(err, context.Canceled) {
				t.Errorf("%s: the caller went away: %v", path, err)
			}
			if !canceled && (!errors.As(err, &timeout) || !timeout.Timeout()) {
				t.Errorf("%s: %v is not a timeout", path, err)
			}
			cancel()
		}
	}
}
