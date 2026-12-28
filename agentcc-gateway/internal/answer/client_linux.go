package answer

import (
	"net"
	"syscall"
)

// tcpNotSentLowat is TCP_NOTSENT_LOWAT, which package syscall does not have.
const tcpNotSentLowat = 25

// setAhead lets c take no more than about size bytes that it cannot send yet, and returns
// the size before. It reports whether the system does so: some refuse it.
var setAhead = func(c *net.TCPConn, size int) (before int, done bool) {
	raw, err := c.SyscallConn()
	if err != nil {
		return 0, false
	}
	_ = raw.Control(func(fd uintptr) {
		ahead := func() (int, error) { return syscall.GetsockoptInt(int(fd), syscall.IPPROTO_TCP, tcpNotSentLowat) }
		if before, err = ahead(); err != nil {
			return
		}
		if syscall.SetsockoptInt(int(fd), syscall.IPPROTO_TCP, tcpNotSentLowat, size) != nil {
			return
		}
		now, err := ahead()
		if done = err == nil && now == size; !done {
			_ = syscall.SetsockoptInt(int(fd), syscall.IPPROTO_TCP, tcpNotSentLowat, before)
		}
	})
	return before, done
}
