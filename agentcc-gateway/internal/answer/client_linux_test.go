package answer

import (
	"context"
	"crypto/tls"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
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

// A large event needs less where the connection of the client takes little ahead, and only
// there.
func TestAConnectionToAClientTakesLittleAhead(t *testing.T) {
	real := setAhead
	for name, test := range map[string]struct {
		secure, h2, refused, unknown bool
		little                       bool
	}{
		"plain":                         {little: true},
		"over TLS":                      {secure: true, little: true},
		"over HTTP/2":                   {secure: true, h2: true},
		"on a system that does not":     {refused: true},
		"of a server that does not say": {unknown: true},
	} {
		t.Run(name, func(t *testing.T) {
			set := 0
			setAhead = func(c *net.TCPConn, size int) bool {
				set++
				return !test.refused && real(c, size)
			}
			t.Cleanup(func() { setAhead = real })

			var conn net.Conn
			m := NewMemory(1)
			s := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				ctx, done := WithMemory(r.Context(), m, "a", chatWeight)
				defer done()
				own, ownDone := WithOwnMemory(context.Background(), ctx)
				defer ownDone()
				want := int64(eventWeight)
				if test.little {
					want = eventWeightLittle
				}
				for of, ctx := range map[string]context.Context{"the request": ctx, "its own call": own} {
					e := NewEvents(ctx, sse, noPause)
					if e.weight != (Weight{Work: want, Sent: want}) {
						t.Errorf("an event of %s needs %+v, want %d", of, e.weight, want)
					}
					e.Close()
				}
				if little := aheadOf(t, conn) == clientAhead; little != test.little {
					t.Errorf("the connection takes %d ahead", aheadOf(t, conn))
				}
			}))
			if !test.unknown {
				s.Config.ConnContext = ToClient
			}
			with := s.Config.ConnContext
			s.Config.ConnContext = func(ctx context.Context, c net.Conn) context.Context {
				conn = c
				if with == nil {
					return ctx
				}
				return with(ctx, c)
			}
			s.EnableHTTP2 = test.h2
			if test.secure {
				s.StartTLS()
			} else {
				s.Start()
			}
			defer s.Close()
			for i := range 3 {
				if reused, major := call(t, s.Client(), s.URL); reused != (i > 0) || (major == 2) != test.h2 {
					t.Errorf("call %d: HTTP/%d, connection reused %t", i, major, reused)
				}
			}
			want := 1
			if test.h2 || test.unknown {
				want = 0
			}
			if set != want {
				t.Errorf("the bound was set %d times in 3 calls, want %d", set, want)
			}
		})
	}
}

// What a client that reads slowly leaves in the connection is bounded.
func TestAClientThatDoesNotReadLeavesLittle(t *testing.T) {
	left := func(bound bool) int {
		all := make(chan int, 1)
		s := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, done := WithMemory(r.Context(), NewMemory(1), "a", chatWeight)
			defer done()
			_ = http.NewResponseController(w).SetWriteDeadline(time.Now().Add(300 * time.Millisecond))
			n := 0
			for part, err := make([]byte, 16<<10), error(nil); err == nil; {
				var took int
				took, err = w.Write(part)
				n += took
			}
			all <- n
		}))
		defer s.Close()
		if bound {
			s.Config.ConnContext = ToClient
		}
		s.Start()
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
	if n := left(true); n > 1<<20 {
		t.Errorf("it left %d bytes", n)
	}
	if n := left(false); n < 1<<20 {
		t.Errorf("without the bound it left only %d bytes, so this test tells nothing", n)
	}
}
