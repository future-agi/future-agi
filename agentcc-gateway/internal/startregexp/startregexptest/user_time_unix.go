//go:build unix

package startregexptest

import (
	"syscall"
	"time"
)

// userTime is the processor time that this process has used outside the kernel.
func userTime() time.Duration {
	var used syscall.Rusage
	if err := syscall.Getrusage(syscall.RUSAGE_SELF, &used); err != nil {
		return 0
	}
	return time.Duration(used.Utime.Nano())
}
