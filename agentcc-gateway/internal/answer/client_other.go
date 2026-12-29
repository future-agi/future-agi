//go:build !linux

package answer

import "syscall"

// setAhead can set nothing here.
var setAhead = func(syscall.Conn, int) (before int, done bool) { return 0, false }
