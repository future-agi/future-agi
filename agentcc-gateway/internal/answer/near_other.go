//go:build !linux || (!amd64 && !arm64)

package answer

import (
	"math"
	"net"
	"time"
)

// measure can read nothing here, so no connection is near.
var measure = func(*net.TCPConn) (buffer int, trip time.Duration) { return 0, math.MaxInt64 }
