package answer

import (
	"context"
	"crypto/tls"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"syscall"
	"testing"
	"time"
)

// aheadOf is what the system says about the bound of c.
func aheadOf(t *testing.T, c net.Conn) (size int) {
	t.Helper()
	if s, ok := c.(*tls.Conn); ok {
		c = s.NetConn()
	}
	raw, err := c.(*net.TCPConn).SyscallConn()
	if err != nil {
		t.Fatal(err)
	}
	if err := raw.Control(func(fd uintptr) {
		size, err = syscall.GetsockoptInt(int(fd), syscall.IPPROTO_TCP, tcpNotSentLowat)
	}); err != nil {
		t.Fatal(err)
	}
	if err != nil {
		t.Fatal(err)
	}
	return size
}

// The first large event of a stream bounds what the connection of its client takes ahead,
// until the request ends. Then the event needs less. All other answers leave the connection
// as it is.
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
			var conn net.Conn
			var before int
			m := NewMemory(1)
			stream := func(ctx context.Context, size int) (held int64) {
				e := NewEvents(ctx, sse, noPause)
				defer e.Close()
				if err := e.Arrived(ctx, []byte(sseEvent(size))); err != nil {
					t.Error(err)
				}
				if e.share != nil {
					held = e.share.Held()
				}
				return held
			}
			s := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				ctx, done := WithMemory(r.Context(), m, "a", chatWeight)
				defer done()
				if now := aheadOf(t, conn); now != before {
					t.Errorf("%s: the connection takes %d ahead at the start, not %d as at first", r.URL.Path, now, before)
				}
				switch r.URL.Path {
				case "/small":
					stream(ctx, 1000)
				case "/whole":
					resp := &http.Response{Body: io.NopCloser(strings.NewReader(strings.Repeat("a", 300_000))), ContentLength: 300_000}
					if _, err := Read(ctx, resp, usualText); err != nil {
						t.Error(err)
					}
				case "/own": // what a call inside the request reads does not go to the client
					own, ownDone := WithOwnMemory(ctx, ctx)
					defer ownDone()
					if held := stream(own, 300_000); held != eventWeight*300_000 {
						t.Errorf("a large event of its own call holds %d", held)
					}
				case "/large":
					want := int64(eventWeight)
					if test.bound {
						want = boundEventWeight
					}
					for range 2 {
						if held := stream(ctx, 300_000); held != want*300_000 {
							t.Errorf("a large event holds %d, want %d", held, want*300_000)
						}
					}
					if now := aheadOf(t, conn); (now == clientAhead) != test.bound {
						t.Errorf("the connection takes %d ahead", now)
					}
					return
				}
				if now := aheadOf(t, conn); now != before {
					t.Errorf("%s: the connection takes %d ahead", r.URL.Path, now)
				}
			}))
			s.Config.ConnContext = func(ctx context.Context, c net.Conn) context.Context {
				conn, before = c, aheadOf(t, c)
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
			for i, path := range []string{"/small", "/large", "/whole", "/own", "/large", "/small"} {
				if reused, major := call(t, s.Client(), s.URL+path); reused != (i > 0) || (major == 2) != test.h2 {
					t.Errorf("%s: HTTP/%d, connection reused %t", path, major, reused)
				}
			}
			allFree(t, m)
		})
	}
}

// What a stream with large events leaves in the connection of a slow client is bounded.
func TestASlowClientLeavesLittle(t *testing.T) {
	left := func(size int) int {
		all := make(chan int, 1)
		s := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			ctx, done := WithMemory(r.Context(), NewMemory(1), "a", chatWeight)
			defer done()
			e := NewEvents(ctx, sse, noPause)
			defer e.Close()
			if err := e.Arrived(ctx, []byte(sseEvent(size))); err != nil {
				t.Error(err)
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
	if n := left(2 * SmallText); n > 1<<20 {
		t.Errorf("it left %d bytes", n)
	}
	if n := left(1000); n < 1<<20 {
		t.Errorf("a stream of small events left only %d bytes, so this test tells nothing", n)
	}
}
