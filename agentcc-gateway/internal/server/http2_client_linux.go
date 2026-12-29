package server

import (
	"net"
	"syscall"
)

// tcpNotSentLowat is TCP_NOTSENT_LOWAT, which package syscall does not have.
const tcpNotSentLowat = 25

// takeLittleAhead lets c take no more than about size bytes that it cannot send yet. It
// reports whether the system does so: some refuse it.
func takeLittleAhead(c *net.TCPConn, size int) (done bool) {
	raw, err := c.SyscallConn()
	if err != nil {
		return false
	}
	_ = raw.Control(func(fd uintptr) {
		if syscall.SetsockoptInt(int(fd), syscall.IPPROTO_TCP, tcpNotSentLowat, size) == nil {
			now, err := syscall.GetsockoptInt(int(fd), syscall.IPPROTO_TCP, tcpNotSentLowat)
			done = err == nil && now == size
		}
	})
	return done
}
