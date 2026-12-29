//go:build amd64 || arm64

package answer

import (
	"context"
	"errors"
	"math"
	"net"
	"net/http"
	"net/http/httptest"
	"net/http/httptrace"
	"syscall"
	"testing"
	"time"
)

// pair returns a TCP connection inside this machine.
func pair(t *testing.T) *net.TCPConn {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	c, err := net.Dial("tcp", l.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	other, err := l.Accept()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _, _ = c.Close(), other.Close() })
	return c.(*net.TCPConn)
}

// bounded is the size that this kernel gives to a near connection.
func bounded(t *testing.T) int {
	t.Helper()
	c := pair(t)
	if err := c.SetReadBuffer(nearBuffer); err != nil {
		t.Fatal(err)
	}
	size, _ := measure(c)
	if fresh, _ := measure(pair(t)); fresh == size {
		t.Fatalf("a new connection has %d bytes too, so nothing can be told", size)
	}
	return size
}

// measureAs replaces measure until the test ends.
func measureAs(t *testing.T, with func(*net.TCPConn) (int, time.Duration)) {
	real := measure
	measure = with
	t.Cleanup(func() { measure = real })
}

func TestMeasure(t *testing.T) {
	c := pair(t)
	if size, trip := measure(c); size <= 0 || trip <= 0 || trip > time.Second {
		t.Errorf("a connection inside this machine: %d bytes, %s", size, trip)
	}
	_ = c.Close()
	if _, trip := measure(c); trip != math.MaxInt64 {
		t.Errorf("a closed connection is %s away, want far", trip)
	}
}

func TestOnlyANearConnectionIsBounded(t *testing.T) {
	size, real := bounded(t), measure
	for _, tt := range []struct {
		name   string
		buffer int
		trip   time.Duration
		want   bool
	}{
		{"near", 128 << 10, time.Microsecond, true},
		{"just near", 2*nearBuffer - 1, nearTrip - 1, true},
		{"far", 128 << 10, nearTrip, false},
		{"not known", 0, math.MaxInt64, false},
		{"not measured", 128 << 10, 0, false},
		{"near, with that size already", 2 * nearBuffer, time.Microsecond, true},
		{"near, with a larger one", 3 << 20, time.Microsecond, false},
	} {
		t.Run(tt.name, func(t *testing.T) {
			measureAs(t, func(*net.TCPConn) (int, time.Duration) { return tt.buffer, tt.trip })
			c := pair(t)
			boundNear(c)
			if got, _ := real(c); (got == size) != tt.want {
				t.Errorf("%d bytes, a bounded connection has %d, want bounded: %v", got, size, tt.want)
			}
		})
	}
	boundNear(struct{ net.Conn }{pair(t)}) // not TCP as far as we can see
}

// dialed makes the connections of c known. Every one of them is near.
func dialed(t *testing.T, c *http.Client) (conns *[]*net.TCPConn, looks *int) {
	t.Helper()
	real := measure
	conns, looks = new([]*net.TCPConn), new(int)
	measureAs(t, func(n *net.TCPConn) (int, time.Duration) {
		*looks++
		size, _ := real(n)
		return size, time.Microsecond
	})
	c.Transport.(*http.Transport).DialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
		n, err := new(net.Dialer).DialContext(ctx, network, addr)
		if err == nil {
			*conns = append(*conns, n.(*net.TCPConn))
		}
		return n, err
	}
	return conns, looks
}

func TestTheBufferOfANearConnectionDoesNotGrow(t *testing.T) {
	size, real := bounded(t), measure
	for _, kind := range []string{"http", "https", "h2"} {
		t.Run(kind, func(t *testing.T) {
			s := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				_, _ = w.Write(make([]byte, 9<<20))
			}))
			if s.EnableHTTP2 = kind == "h2"; kind == "http" {
				s.Start()
			} else {
				s.StartTLS()
			}
			defer s.Close()
			c := s.Client()
			conns, looks := dialed(t, c)
			c.Transport = Near(c.Transport)
			for range 4 {
				if _, major := call(t, c, s.URL); (major == 2) != (kind == "h2") {
					t.Fatalf("HTTP/%d", major)
				}
			}
			if kind == "h2" {
				if *looks != 0 {
					t.Error("a connection with HTTP/2 was looked at")
				}
				return
			}
			if len(*conns) != 1 {
				t.Fatalf("%d connections", len(*conns))
			}
			if got, _ := real((*conns)[0]); got != size {
				t.Errorf("%d bytes after large answers, want %d", got, size)
			}
		})
	}
}

// A connection can start with the size of a bounded one, when that is the default of the
// host. The kernel raises such a buffer until somebody sets it.
func TestANearConnectionThatStartsWithTheSizeDoesNotGrow(t *testing.T) {
	const bufferLock = 72 // SO_BUF_LOCK
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write(make([]byte, 9<<20))
	}))
	defer s.Close()
	c, real := s.Client(), measure
	conns, _ := dialed(t, c)
	transport := c.Transport.(*http.Transport)
	dial := transport.DialContext
	transport.DialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
		n, err := dial(ctx, network, addr)
		if err != nil {
			return nil, err
		}
		if err := n.(*net.TCPConn).SetReadBuffer(nearBuffer); err != nil {
			return nil, err
		}
		raw, err := n.(*net.TCPConn).SyscallConn()
		if err != nil {
			return nil, err
		}
		_ = raw.Control(func(fd uintptr) { err = syscall.SetsockoptInt(int(fd), syscall.SOL_SOCKET, bufferLock, 0) })
		return n, err
	}
	c.Transport = Near(transport)
	for range 4 {
		call(t, c, s.URL)
	}
	if len(*conns) != 1 {
		t.Fatalf("%d connections", len(*conns))
	}
	if got, _ := real((*conns)[0]); got != 2*nearBuffer {
		t.Errorf("%d bytes after large answers, want %d", got, 2*nearBuffer)
	}
}

// net/http keeps the connection of a call that went away, and calls it reused from then on.
func TestAConnectionIsBoundedAtItsFirstUse(t *testing.T) {
	size, real := bounded(t), measure
	s := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	defer s.Close()
	c := s.Client()
	conns, _ := dialed(t, c)
	transport := c.Transport.(*http.Transport)
	dial, first := transport.DialContext, true
	started, resume, over := make(chan struct{}), make(chan struct{}), make(chan struct{})
	defer close(over)
	transport.DialContext = func(_ context.Context, network, addr string) (net.Conn, error) {
		if !first {
			<-over
			return nil, errors.New("only one connection")
		}
		first = false
		close(started)
		<-resume
		return dial(context.Background(), network, addr)
	}
	c.Transport = Near(transport)

	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	gone := make(chan error)
	go func() {
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, s.URL, nil)
		if err == nil {
			_, err = c.Do(req) //nolint:bodyclose // it fails
		}
		gone <- err
	}()
	<-started
	cancel()
	if err := <-gone; !errors.Is(err, context.Canceled) {
		t.Fatalf("the first call: %v", err)
	}
	close(resume)
	if reused, _ := call(t, c, s.URL); !reused {
		t.Fatal("net/http does not call it reused any more")
	}
	if got, _ := real((*conns)[0]); got != size {
		t.Errorf("%d bytes, want %d", got, size)
	}
}

// The answer says whether its connection is bounded, over all that the client puts between.
func TestAnAnswerKnowsWhetherItsConnectionIsBounded(t *testing.T) {
	size := bounded(t)
	for _, tt := range []struct {
		name   string
		buffer int
		trip   time.Duration
		want   bool
	}{
		{"near", 128 << 10, time.Microsecond, true},
		{"near, bounded before", size, time.Microsecond, true},
		{"near, with a larger buffer", 3 << 20, time.Microsecond, false},
		{"far", 128 << 10, nearTrip, false},
		{"not known", 0, math.MaxInt64, false},
	} {
		for _, kind := range []string{"http", "https", "h2"} {
			t.Run(tt.name+", "+kind, func(t *testing.T) {
				measureAs(t, func(*net.TCPConn) (int, time.Duration) { return tt.buffer, tt.trip })
				s := httptest.NewUnstartedServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
				if s.EnableHTTP2 = kind == "h2"; kind == "http" {
					s.Start()
				} else {
					s.StartTLS()
				}
				defer s.Close()
				c := s.Client()
				c.Transport, c.Timeout = Near(c.Transport), time.Minute
				for range 2 {
					resp, err := c.Get(s.URL)
					if err != nil {
						t.Fatal(err)
					}
					_ = resp.Body.Close()
					if got := isBounded(resp); got != (tt.want && kind != "h2") {
						t.Errorf("bounded: %t", got)
					}
				}
			})
		}
	}
}

// net/http sends a call again when its used connection turns out to be closed. What counts
// is the connection that brings the answer.
func TestACallThatIsSentAgainHasItsLastConnection(t *testing.T) {
	for _, first := range []bool{true, false} {
		s := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
		defer s.Close()
		trips := map[bool]time.Duration{true: time.Microsecond, false: nearTrip}
		looks := 0
		measureAs(t, func(*net.TCPConn) (int, time.Duration) {
			looks++ // the second call has the used connection, and then a new one
			return 128 << 10, trips[(looks <= 2) == first]
		})
		c := s.Client()
		c.Transport = Near(c.Transport)
		for i, want := range []bool{first, !first} {
			// The trace of the caller runs after the one of Near.
			ctx := httptrace.WithClientTrace(t.Context(), &httptrace.ClientTrace{GotConn: func(got httptrace.GotConnInfo) {
				if got.Reused {
					_ = got.Conn.Close()
				}
			}})
			r, _ := http.NewRequestWithContext(ctx, http.MethodGet, s.URL, nil)
			resp, err := c.Do(r)
			if err != nil {
				t.Fatal(err)
			}
			_ = resp.Body.Close()
			if got := isBounded(resp); got != want {
				t.Errorf("call %d, the first connection bounded: %t, its answer: %t", i+1, first, got)
			}
		}
		if looks != 3 {
			t.Errorf("%d connections were given to two calls, want 3", looks)
		}
	}
}
