//go:build amd64 || arm64

package answer

import (
	"math"
	"net"
	"syscall"
	"time"
	"unsafe"
)

// tcpInfo is the start of the kernel's struct tcp_info. syscall.TCPInfo ends before minRTT.
type tcpInfo struct {
	_      [148]byte
	minRTT uint32 // microseconds, math.MaxUint32 when there is none
}

// measure returns the receive buffer of c and the shortest round trip that the kernel saw.
// A clock of the gateway would also count the wait for a processor. What cannot be read
// makes c a far connection.
var measure = func(c *net.TCPConn) (buffer int, trip time.Duration) {
	trip = math.MaxInt64
	raw, err := c.SyscallConn()
	if err != nil {
		return 0, trip
	}
	_ = raw.Control(func(fd uintptr) {
		size, err := syscall.GetsockoptInt(int(fd), syscall.SOL_SOCKET, syscall.SO_RCVBUF)
		if err != nil {
			return
		}
		var info tcpInfo
		length := uint32(unsafe.Sizeof(info))
		_, _, errno := syscall.Syscall6(syscall.SYS_GETSOCKOPT, fd, syscall.IPPROTO_TCP, syscall.TCP_INFO,
			uintptr(unsafe.Pointer(&info)), uintptr(unsafe.Pointer(&length)), 0)
		if errno == 0 && length == uint32(unsafe.Sizeof(info)) {
			buffer, trip = size, time.Duration(info.minRTT)*time.Microsecond
		}
	})
	return buffer, trip
}
