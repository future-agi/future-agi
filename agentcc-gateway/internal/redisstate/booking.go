package redisstate

import (
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
)

// A booking adds to a counter. The Redis client sends a command again when the
// connection ended before the answer, and Redis can have run it by then. So each booking
// has an id of its own: the script that adds sets a marker with it, and adds nothing when
// the marker is there. The id is one of the booking and not of the call, so that a second
// cost of the same call still counts.

// bookingLife is how long the marker of a booking stays, in seconds: a minute more than
// the client can take to send it for the last time. That is two tries of managedOpTimeout,
// and with a server that answers late a write and a read, a new connection with up to four
// commands of its own, and the last write, each for the client's own timeout.
func (c *Client) bookingLife() int64 {
	return ttlSeconds(time.Minute + 2*managedOpTimeout + 12*c.timeout)
}

// markerLife is bookingLife. For a late booking, of a call that waited for its cost, it is
// longer: another gateway may book the call until billing.LateBookingWindow after its
// settlement.
func (c *Client) markerLife(late bool) int64 {
	if late {
		return ttlSeconds(billing.LateBookingWindow + 15*time.Minute)
	}
	return c.bookingLife()
}
