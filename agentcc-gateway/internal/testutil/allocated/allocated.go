// Package allocated measures how much memory the work on a body allocates.
package allocated

import (
	"math"
	"runtime"
)

// PerByte is how many bytes work allocates for each of the size bytes of a body. What
// other goroutines allocate counts too, so it is the least of a few runs. No buffer of
// a sync.Pool is left from the run before.
func PerByte(size int, work func()) float64 {
	least := math.Inf(1)
	var before, after runtime.MemStats
	for range 5 {
		runtime.GC()
		runtime.GC()
		runtime.ReadMemStats(&before)
		work()
		runtime.ReadMemStats(&after)
		least = min(least, float64(after.TotalAlloc-before.TotalAlloc)/float64(size))
	}
	return least
}
