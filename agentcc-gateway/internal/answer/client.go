package answer

import (
	"context"
	"crypto/tls"
	"net"
)

// clientAhead is what the connection to a client takes of a stream with large events before
// it can send it. What is on its way comes on top, so it costs a fast or a far client no
// speed.
const clientAhead = 128 << 10

type clientKey struct{}

// ToClient returns ctx for the requests of c, the connection of a client. It is for
// http.Server.ConnContext.
func ToClient(ctx context.Context, c net.Conn) context.Context {
	return context.WithValue(ctx, clientKey{}, c)
}

// eventWeight is what the large events of a stream to the client of h need. The first one
// bounds what the connection takes ahead, until the request ends. An answer that is no such
// stream leaves the connection as it is: its request ends when the connection has taken it.
func (h *holder) eventWeight() Weight {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.unbound == nil && !h.ended {
		h.unbound = boundAhead(h.client)
	}
	if h.unbound == nil {
		return Weight{Work: eventWeight, Sent: eventWeight}
	}
	return Weight{Work: boundEventWeight, Sent: boundEventWeight}
}

// boundAhead bounds what c takes ahead, and returns what ends that, nil when c has no bound.
// It leaves HTTP/2 as it is: its streams share one connection.
func boundAhead(c net.Conn) (unbound func()) {
	if t, ok := c.(*tls.Conn); ok {
		if t.ConnectionState().NegotiatedProtocol == "h2" {
			return nil
		}
		c = t.NetConn()
	}
	t, ok := c.(*net.TCPConn)
	if !ok {
		return nil
	}
	before, ok := setAhead(t, clientAhead)
	if !ok {
		return nil
	}
	return func() { setAhead(t, before) }
}
