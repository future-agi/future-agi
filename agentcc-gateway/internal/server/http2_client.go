package server

import (
	"crypto/tls"
	"errors"
	"net"
	"net/http"
	"os"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
)

const (
	// http2ClientPause is how long an HTTP/2 client may take nothing while data waits for it.
	http2ClientPause = time.Minute
	// http2ClientAhead is what an HTTP/2 connection takes before it can send it. It is
	// little, so that a slow client is seen to take something all the time.
	http2ClientAhead = 128 << 10
)

// endStoppedHTTP2Clients returns ln for s to serve over TLS. An HTTP/2 connection fails when
// its client takes nothing for that long, and s then ends all requests on it. On a system
// where a connection cannot take only a little ahead, nothing changes.
//
// It is below TLS because a write that ran into a deadline cannot go on above it: there, the
// time would count for a whole frame.
func endStoppedHTTP2Clients(s *http.Server, ln net.Listener, pause time.Duration) net.Listener {
	s.ConnState = func(c net.Conn, state http.ConnState) {
		secure, ok := c.(*tls.Conn)
		if !ok || state != http.StateActive || secure.ConnectionState().NegotiatedProtocol != "h2" {
			return
		}
		if c, ok := secure.NetConn().(*pausingConn); ok && answer.TakeLittleAhead(c, http2ClientAhead) {
			c.pause.Store(int64(pause))
		}
	}
	return pausingListener{ln}
}

type pausingListener struct{ net.Listener }

func (l pausingListener) Accept() (net.Conn, error) {
	c, err := l.Listener.Accept()
	if t, ok := c.(*net.TCPConn); ok {
		return &pausingConn{TCPConn: t}, err
	}
	return c, err
}

// pausingConn is a connection whose writes fail when it takes nothing for pause, a
// time.Duration; 0 is no limit. A deadline of its user counts instead.
type pausingConn struct {
	*net.TCPConn
	pause    atomic.Int64
	deadline atomic.Bool
}

func (c *pausingConn) SetDeadline(t time.Time) error {
	c.deadline.Store(!t.IsZero())
	return c.TCPConn.SetDeadline(t)
}

func (c *pausingConn) SetWriteDeadline(t time.Time) error {
	c.deadline.Store(!t.IsZero())
	return c.TCPConn.SetWriteDeadline(t)
}

func (c *pausingConn) Write(p []byte) (n int, err error) {
	pause := time.Duration(c.pause.Load())
	if pause == 0 || c.deadline.Load() {
		return c.TCPConn.Write(p)
	}
	for last := time.Now(); ; {
		if err := c.TCPConn.SetWriteDeadline(time.Now().Add(pause / 6)); err != nil {
			return n, err
		}
		took, err := c.TCPConn.Write(p[n:])
		n += took
		if err == nil || c.deadline.Load() || !errors.Is(err, os.ErrDeadlineExceeded) {
			return n, err
		}
		if took > 0 {
			last = time.Now()
		} else if time.Since(last) >= pause {
			return n, err
		}
	}
}
