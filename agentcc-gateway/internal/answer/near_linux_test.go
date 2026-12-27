//go:build amd64 || arm64

package answer

import (
	"context"
	"errors"
	"math"
	"net"
	"net/http"
	"net/http/httptest"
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
		{"near, with that size already", 2 * nearBuffer, time.Microsecond, false},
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
