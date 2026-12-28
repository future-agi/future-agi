//go:build !linux

package answer

import "net"

// setAhead can set nothing here.
var setAhead = func(*net.TCPConn, int) (before int, done bool) { return 0, false }
