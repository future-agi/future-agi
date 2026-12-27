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

// Transport returns t, the transport of a client that calls models. Over HTTP/2 a
// provider goes on sending an answer that nobody reads. With t, such an answer holds
// only what suits the memory of the gateway. Call it before the first use of t.
func Transport(t *http.Transport) *http.Transport {
	h2 := http.HTTP2Config{}
	if t.HTTP2 != nil {
		h2 = *t.HTTP2
	}
	h2.MaxReceiveBufferPerStream = unread(debug.SetMemoryLimit(-1))
	t.HTTP2 = &h2
	return t
}

// unread is the most that one unread answer holds under a Go memory limit. Without a
// limit, the limit is math.MaxInt64.
func unread(limit int64) int {
	return int(min(max(limit/unreadShare, minUnread), maxUnread))
}
