package answer

import (
	"context"
	"crypto/tls"
	"net"
	"sync"
)

// clientAhead is what the connection to a client takes of an answer before it can send it.
// What is on its way comes on top, so it costs a fast or a far client no speed.
const clientAhead = 128 << 10

type clientKey struct{}

// ToClient returns ctx for the requests of c, the connection of a client. It is for
// http.Server.ConnContext. The first request that takes memory (WithMemory) bounds what the
// connection takes ahead, because only then its protocol is known.
func ToClient(ctx context.Context, c net.Conn) context.Context {
	return context.WithValue(ctx, clientKey{}, sync.OnceValue(func() bool { return boundAhead(c) }))
}

// takesLittleAhead reports whether the connection to the client of ctx has that bound.
func takesLittleAhead(ctx context.Context) bool {
	bound, ok := ctx.Value(clientKey{}).(func() bool)
	return ok && bound()
}

// boundAhead leaves HTTP/2 as it is: its streams share one connection.
func boundAhead(c net.Conn) bool {
	if t, ok := c.(*tls.Conn); ok {
		if t.ConnectionState().NegotiatedProtocol == "h2" {
			return false
		}
		c = t.NetConn()
	}
	t, ok := c.(*net.TCPConn)
	return ok && setAhead(t, clientAhead)
}
