package redisstate

import (
	"crypto/rand"
	"time"
)

// What is given back to a counter is taken out of it, and taken out twice it lets a
// call through that the limit does not allow. The Redis client sends a command again
// when the connection ended before the answer, and Redis can have run it by then. So
// each give-back has a marker of its own: the script that takes something out sets
// the marker first, and does nothing when it is there already.

// giveBackLife is how long a marker stays: as long as the minute that is given back
// to.
const giveBackLife = RPMWindowSeconds * int64(time.Second/time.Millisecond)

// giveBackMarkerLua ends a script that ran before. KEYS[1] is the marker, ARGV[1] its
// life in milliseconds.
const giveBackMarkerLua = `
if not redis.call('SET',KEYS[1],'1','NX','PX',ARGV[1]) then return 0 end
`

// giveBackMarker is the marker of a new give-back to counter, in the same slot of a
// Redis cluster when counter names one.
func giveBackMarker(counter string) string { return counter + ":back:" + rand.Text() }
