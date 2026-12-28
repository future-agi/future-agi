package answer

import (
	"context"
	"crypto/tls"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"syscall"
	"testing"
	"time"
)

type testConn struct{}

// aheadOf is what the system says about the bound of c.
func aheadOf(t *testing.T, c net.Conn) (size int) {
	t.Helper()
	if s, ok := c.(*tls.Conn); ok {
		c = s.NetConn()
	}
	raw, err := c.(*net.TCPConn).SyscallConn()
	if err == nil {
		var failed error
		err = raw.Control(func(fd uintptr) {
			size, failed = syscall.GetsockoptInt(int(fd), syscall.IPPROTO_TCP, tcpNotSentLowat)
		})
		err = errors.Join(err, failed)
	}
	if err != nil {
		t.Error(err)
	}
	return size
}

// The first large event of a stream bounds what the connection of its client takes ahead,
// until the request ends or its answer goes out whole. Then the event needs less. All other
// answers leave the connection as it is.
func TestALargeEventBoundsTheConnectionOfItsClient(t *testing.T) {
	real := setAhead
	for name, test := range map[string]struct {
		secure, h2, refused, unknown bool
		bound                        bool
	}{
		"plain":                         {bound: true},
		"over TLS":                      {secure: true, bound: true},
		"over HTTP/2":                   {secure: true, h2: true},
		"on a system that does not":     {refused: true},
		"of a server that does not say": {unknown: true},
	} {
		t.Run(name, func(t *testing.T) {
			if test.refused {
				setAhead = func(*net.TCPConn, int) (int, bool) { return 0, false }
				t.Cleanup(func() { setAhead = real })
			}
			m := NewMemory(1)
			event := func(ctx context.Context, size int, weight int64) {
				t.Helper()
				e := NewEvents(ctx, sse, noPause)
				defer e.Close()
				if err := e.Arrived(ctx, []byte(sseEvent(size))); err != nil {
					t.Error(err)
				}
				if e.share == nil {
					t.Error("the event holds nothing")
				} else if held := e.share.Held(); size > SmallText && held != weight*int64(size) {
					t.Errorf("a large event holds %d, want %d", held, weight*int64(size))
				}
			}
			weight := int64(eventWeight)
			if test.bound {
				weight = boundEventWeight
			}
			s := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				conn := r.Context().Value(testConn{}).(net.Conn)
				before := aheadOf(t, conn)
				as := func(step string, bound bool) {
					t.Helper()
					want := before
					if bound {
						want = clientAhead
					}
					if now := aheadOf(t, conn); now != want {
						t.Errorf("%s: the connection takes %d ahead, want %d", step, now, want)
					}
				}
				ctx, done := WithMemory(r.Context(), m, "a", chatWeight)
				defer done()

				event(ctx, 1000, 0)
				as("a small event", false)

				resp := &http.Response{Body: io.NopCloser(strings.NewReader(strings.Repeat("a", 300_000))), ContentLength: 300_000}
				if _, err := Read(ctx, resp, usualText); err != nil {
					t.Error(err)
				}
				as("a whole answer", false)

				own, ownDone := WithOwnMemory(ctx, ctx)
				event(own, 300_000, eventWeight)
				ownDone()
				as("a call inside the request", false)

				for range 2 {
					event(ctx, 300_000, weight)
					as("a large event", test.bound)
				}
				if _, err := Encode(ctx, "all of it"); err != nil {
					t.Error(err)
				}
				as("the events as one answer", false)

				event(ctx, 300_000, weight)
				as("one more large event", test.bound)
				done()
				as("the end of the request", false)

				late := NewEvents(ctx, sse, noPause)
				if err := late.Arrived(ctx, []byte(sseEvent(300_000))); err != nil {
					t.Error(err)
				}
				late.Close()
				as("an event after the end", false)
			}))
			s.Config.ConnContext = func(ctx context.Context, c net.Conn) context.Context {
				ctx = context.WithValue(ctx, testConn{}, c)
				if test.unknown {
					return ctx
				}
				return ToClient(ctx, c)
			}
			s.EnableHTTP2 = test.h2
			if test.secure {
				s.StartTLS()
			} else {
				s.Start()
			}
			defer s.Close()
			if _, major := call(t, s.Client(), s.URL); (major == 2) != test.h2 {
				t.Errorf("HTTP/%d", major)
			}
			allFree(t, m)
		})
	}
}

// What a stream with large events leaves in the connection of a slow client is bounded, and
// only until the request ends.
func TestASlowClientLeavesLittle(t *testing.T) {
	left := func(size int, ended bool) int {
		all := make(chan int, 1)
		s := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			ctx, done := WithMemory(r.Context(), NewMemory(1), "a", chatWeight)
			defer done()
			e := NewEvents(ctx, sse, noPause)
			defer e.Close()
			if err := e.Arrived(ctx, []byte(sseEvent(size))); err != nil {
				t.Error(err)
			}
			if ended {
				done()
			}
			_ = http.NewResponseController(w).SetWriteDeadline(time.Now().Add(300 * time.Millisecond))
			n := 0
			for part, err := make([]byte, 16<<10), error(nil); err == nil; {
				var took int
				took, err = w.Write(part)
				n += took
			}
			all <- n
		}))
		s.Config.ConnContext = ToClient
		s.Start()
		defer s.Close()
		c, err := net.Dial("tcp", s.Listener.Addr().String())
		if err != nil {
			t.Fatal(err)
		}
		defer c.Close()
		if err := c.(*net.TCPConn).SetReadBuffer(64 << 10); err != nil {
			t.Fatal(err)
		}
		if _, err := io.WriteString(c, "GET / HTTP/1.1\r\nHost: a\r\n\r\n"); err != nil {
			t.Fatal(err)
		}
		return <-all
	}
	if n := left(2*SmallText, false); n > 1<<20 {
		t.Errorf("it left %d bytes", n)
	}
	if n := left(2*SmallText, true); n < 1<<20 {
		t.Errorf("after the end of the request it left only %d bytes", n)
	}
	if n := left(1000, false); n < 1<<20 {
		t.Errorf("a stream of small events left only %d bytes, so this test tells nothing", n)
	}
}
