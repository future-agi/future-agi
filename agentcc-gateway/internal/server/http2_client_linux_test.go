package server

import (
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

// pacedConn reads at most perSecond bytes per second, and nothing at all when that is 0, once
// it has read the first 128 KB.
type pacedConn struct {
	net.Conn
	perSecond int
	read      int
	closed    <-chan struct{}
}

func (c *pacedConn) Read(p []byte) (int, error) {
	if c.read > 128<<10 {
		if c.perSecond == 0 {
			<-c.closed
			return 0, net.ErrClosed
		}
		p = p[:min(len(p), 16<<10)]
		time.Sleep(time.Duration(len(p)) * time.Second / time.Duration(c.perSecond))
	}
	n, err := c.Conn.Read(p)
	c.read += n
	return n, err
}

// An HTTP/2 client that takes nothing for a while loses its connection, with all requests on
// it. One that reads slowly gets its whole answer, also in a frame that takes longer than that.
func TestAnHTTP2ClientThatTakesNothingLosesItsConnection(t *testing.T) {
	const pause, size = 3 * time.Second, 8 << 20
	for name, test := range map[string]struct {
		perSecond, streams int
		ends               bool
	}{
		"takes nothing": {perSecond: 0, streams: 4, ends: true},
		"reads slowly":  {perSecond: 1 << 20, streams: 1},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			written := make(chan error, test.streams)
			s := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				_, err := w.Write(make([]byte, size))
				written <- err
			}))
			s.EnableHTTP2 = true
			s.Listener = endStoppedHTTP2Clients(s.Config, s.Listener, pause)
			s.StartTLS()
			defer s.Close()
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			c := s.Client()
			transport := c.Transport.(*http.Transport)
			transport.HTTP2 = &http.HTTP2Config{MaxReadFrameSize: size, MaxReceiveBufferPerStream: 2 * size, MaxReceiveBufferPerConnection: 64 << 20}
			transport.DialContext = func(ctx context.Context, network, _ string) (net.Conn, error) {
				conn, err := new(net.Dialer).DialContext(ctx, network, s.Listener.Addr().String())
				if err != nil {
					return nil, err
				}
				if err := conn.(*net.TCPConn).SetReadBuffer(64 << 10); err != nil { // so that it is full soon
					return nil, err
				}
				return &pacedConn{Conn: conn, perSecond: test.perSecond, closed: ctx.Done()}, nil
			}
			got := make(chan int64, test.streams)
			for range test.streams {
				go func() {
					var n int64
					req, _ := http.NewRequestWithContext(ctx, http.MethodGet, s.URL, nil)
					if resp, err := c.Do(req); err == nil {
						n, _ = io.Copy(io.Discard, resp.Body)
						_ = resp.Body.Close()
					}
					got <- n
				}()
			}
			for range test.streams {
				select {
				case err := <-written:
					if (err != nil) != test.ends {
						t.Errorf("the answer ends with %v", err)
					}
				case <-time.After(30 * time.Second):
					t.Fatal("the request does not end")
				}
			}
			if !test.ends {
				if n := <-got; n != size {
					t.Errorf("the client got %d bytes of %d", n, size)
				}
			}
		})
	}
}

// takenAhead is TCP_NOTSENT_LOWAT of the socket of this process whose other end is client.
func takenAhead(t *testing.T, client net.Addr) int {
	t.Helper()
	fds, err := os.ReadDir("/proc/self/fd")
	if err != nil {
		t.Fatal(err)
	}
	for _, f := range fds {
		fd, _ := strconv.Atoi(f.Name())
		peer, err := syscall.Getpeername(fd)
		if err != nil {
			continue
		}
		var addr string
		switch p := peer.(type) {
		case *syscall.SockaddrInet4:
			addr = (&net.TCPAddr{IP: p.Addr[:], Port: p.Port}).String()
		case *syscall.SockaddrInet6:
			addr = (&net.TCPAddr{IP: p.Addr[:], Port: p.Port}).String()
		}
		if addr != client.String() {
			continue
		}
		size, err := syscall.GetsockoptInt(fd, syscall.IPPROTO_TCP, tcpNotSentLowat)
		if err != nil {
			t.Fatal(err)
		}
		return size
	}
	t.Fatalf("no socket of the gateway for %s", client)
	return 0
}

// The HTTPS listener serves its HTTP/2 connections that way, and no others.
func TestTheHTTPSListenerEndsStoppedHTTP2Clients(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"c1","object":"chat.completion","model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}]}`)
	}))
	t.Cleanup(upstream.Close)
	g := startTLSGateway(t, upstream.URL, nil)
	for name, h2 := range map[string]bool{"HTTP/1.1": false, "HTTP/2": true} {
		t.Run(name, func(t *testing.T) {
			c := g.client(h2)
			var client net.Addr
			c.Transport.(*http.Transport).DialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
				conn, err := new(net.Dialer).DialContext(ctx, network, addr)
				if err == nil {
					client = conn.LocalAddr()
				}
				return conn, err
			}
			defer c.CloseIdleConnections()
			resp, err := c.Post(g.httpsURL+"/v1/chat/completions", "application/json",
				strings.NewReader(`{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`))
			if err != nil {
				t.Fatal(err)
			}
			body, err := io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			if err != nil || resp.StatusCode != http.StatusOK || (resp.ProtoMajor == 2) != h2 {
				t.Fatalf("%s %s: %s %v", resp.Proto, resp.Status, body, err)
			}
			if size := takenAhead(t, client); (size == http2ClientAhead) != h2 {
				t.Errorf("the connection takes %d ahead", size)
			}
		})
	}
}

// A write waits for as long as its client takes something, however long that is in all. A
// deadline of the user of the connection counts instead of the limit.
func TestAPausingConnWritesAsItsUserWants(t *testing.T) {
	const size = 64 << 20
	for name, test := range map[string]struct {
		pause, deadline, readEach time.Duration
		atLeast, atMost           time.Duration
		err                       error
	}{
		"takes nothing":        {pause: 600 * time.Millisecond, atLeast: 600 * time.Millisecond, atMost: 10 * time.Second, err: os.ErrDeadlineExceeded},
		"takes something":      {pause: 3 * time.Second, readEach: 500 * time.Millisecond, atLeast: 3 * time.Second, atMost: time.Minute},
		"deadline of the user": {pause: time.Minute, deadline: 300 * time.Millisecond, atLeast: 300 * time.Millisecond, atMost: 10 * time.Second, err: os.ErrDeadlineExceeded},
	} {
		t.Run(name, func(t *testing.T) {
			ln, err := net.Listen("tcp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			defer ln.Close()
			client, err := net.Dial("tcp", ln.Addr().String())
			if err != nil {
				t.Fatal(err)
			}
			defer client.Close()
			if test.readEach > 0 {
				go func() {
					for err := error(nil); err == nil; time.Sleep(test.readEach) {
						_, err = io.CopyN(io.Discard, client, size/10)
					}
				}()
			}
			accepted, err := pausingListener{ln}.Accept()
			if err != nil {
				t.Fatal(err)
			}
			defer accepted.Close()
			c := accepted.(*pausingConn)
			c.pause.Store(int64(test.pause))
			defer time.AfterFunc(test.atMost, func() { _ = c.Close() }).Stop() // it ends in any case
			start := time.Now()
			if test.deadline > 0 {
				if err := c.SetWriteDeadline(start.Add(test.deadline)); err != nil {
					t.Fatal(err)
				}
			}
			n, err := c.Write(make([]byte, size))
			if took := time.Since(start); !errors.Is(err, test.err) || took < test.atLeast || took > test.atMost {
				t.Errorf("the write ends after %s with %v", took, err)
			}
			if (n == size) != (test.err == nil) {
				t.Errorf("the connection took %d bytes", n)
			}
		})
	}
}
