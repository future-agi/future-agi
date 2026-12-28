package answer

import (
	"context"
	"crypto/tls"
	"net"
	"net/http"
	"net/http/httptrace"
	"sync/atomic"
	"time"
)

const (
	// nearBuffer is what a near connection is given to hold. The kernel doubles it.
	nearBuffer = 128 << 10

	// nearTrip ends what is near. A far connection needs a large buffer for its speed: it
	// carries at most one buffer in each round trip.
	nearTrip = 5 * time.Millisecond
)

// Near returns next with a bound on what the kernel holds of an answer that the gateway
// does not read yet. Over HTTP/1.1 a connection to a server nearby gets a receive buffer
// that does not grow. HTTP/2 has a bound of its own, see Transport.
func Near(next http.RoundTripper) http.RoundTripper { return near{next} }

type near struct{ next http.RoundTripper }

func (n near) RoundTrip(r *http.Request) (*http.Response, error) {
	// Each call has its own trace, because WithClientTrace changes the one it gets.
	var bounded atomic.Bool // of the last connection: net/http can send a call again
	trace := &httptrace.ClientTrace{GotConn: func(got httptrace.GotConnInfo) { bounded.Store(boundNear(got.Conn)) }}
	resp, err := n.next.RoundTrip(r.WithContext(httptrace.WithClientTrace(r.Context(), trace)))
	if resp != nil && resp.Request != nil {
		resp.Request = resp.Request.WithContext(context.WithValue(resp.Request.Context(), boundedKey{}, bounded.Load()))
	}
	return resp, err
}

type boundedKey struct{}

// isBounded reports whether the receive buffer of the connection of resp cannot grow. An
// answer that did not come through Near counts as one whose buffer can.
func isBounded(resp *http.Response) bool {
	if resp.Request == nil {
		return false
	}
	bounded, _ := resp.Request.Context().Value(boundedKey{}).(bool)
	return bounded
}

// CloseIdleConnections is what http.Client looks for to close them.
func (n near) CloseIdleConnections() {
	if c, ok := n.next.(interface{ CloseIdleConnections() }); ok {
		c.CloseIdleConnections()
	}
}

// Unwrap returns the transport below.
func (n near) Unwrap() http.RoundTripper { return n.next }

// boundNear runs for every call, because net/http can report a connection as reused before
// its first use. A larger buffer stays as it is: a smaller one would lose what is on its
// way. One that has the size already is set too, because the kernel can raise it until then.
// A round trip of 0 is one that the system did not measure. It reports whether the buffer
// can no longer grow.
func boundNear(c net.Conn) bool {
	if t, ok := c.(*tls.Conn); ok {
		if t.ConnectionState().NegotiatedProtocol == "h2" {
			return false
		}
		c = t.NetConn()
	}
	t, ok := c.(*net.TCPConn)
	if !ok {
		return false
	}
	buffer, trip := measure(t)
	if trip <= 0 || trip >= nearTrip || buffer > 2*nearBuffer {
		return false
	}
	return t.SetReadBuffer(nearBuffer) == nil
}
