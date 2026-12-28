package answer

import (
	"net/http"
	"runtime/debug"
)

// How much of one answer an HTTP/2 connection takes before the gateway reads it.
const (
	minUnread = 256 << 10
	maxUnread = 4 << 20 // the default of net/http

	// unreadShare of the Go memory limit goes to one unread answer: 1 MiB in a
	// container of 4 GiB, whose limit is 80 % of that.
	unreadShare = 3200
)

// Transport returns the transport of a client that calls models or agents, made of t. They
// go on sending an answer that nobody reads. Over HTTP/2 such an answer holds only what
// suits the memory of the gateway. For HTTP/1.1 see Near. Call it before the first use of t.
func Transport(t *http.Transport) http.RoundTripper {
	h2 := http.HTTP2Config{}
	if t.HTTP2 != nil {
		h2 = *t.HTTP2
	}
	h2.MaxReceiveBufferPerStream = unread(debug.SetMemoryLimit(-1))
	t.HTTP2 = &h2
	return Near(t)
}

// unread is the most that one unread answer holds under a Go memory limit. Without a
// limit, the limit is math.MaxInt64.
func unread(limit int64) int {
	return int(min(max(limit/unreadShare, minUnread), maxUnread))
}
