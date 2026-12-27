//go:build unix

package toolrouter

import (
	"syscall"
	"time"
)

// processCPUTime returns the total user + system CPU time consumed by this
// process so cold catalog load checks measure work done by the loader rather
// than wall-clock scheduler wait under parallel test packages.
func processCPUTime() time.Duration {
	var ru syscall.Rusage
	if err := syscall.Getrusage(syscall.RUSAGE_SELF, &ru); err != nil {
		return 0
	}
	return time.Duration(ru.Utime.Nano() + ru.Stime.Nano())
}
