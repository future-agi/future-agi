//go:build !unix

package toolrouter

import "time"

func processCPUTime() time.Duration {
	return 0
}
