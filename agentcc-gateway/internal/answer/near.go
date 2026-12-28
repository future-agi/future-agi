package answer

import (
	"crypto/tls"
	"net"
	"net/http"
	"net/http/httptrace"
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
	trace := &httptrace.ClientTrace{GotConn: func(got httptrace.GotConnInfo) { boundNear(got.Conn) }}
	return n.next.RoundTrip(r.WithContext(httptrace.WithClientTrace(r.Context(), trace)))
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
// its first use. A buffer of the wanted size or above stays as it is: a smaller one would
// lose what is on its way. A round trip of 0 is one that the system did not measure.
func boundNear(c net.Conn) {
	if t, ok := c.(*tls.Conn); ok {
		if t.ConnectionState().NegotiatedProtocol == "h2" {
			return
		}
		c = t.NetConn()
	}
	t, ok := c.(*net.TCPConn)
	if !ok {
		return
	}
	if buffer, trip := measure(t); buffer < 2*nearBuffer && trip > 0 && trip < nearTrip {
		_ = t.SetReadBuffer(nearBuffer)
	}
}
