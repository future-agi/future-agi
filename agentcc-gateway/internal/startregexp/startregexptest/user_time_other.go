//go:build !unix

package startregexptest

import "time"

// userTime is not known here, so InProportion never fails.
func userTime() time.Duration { return 0 }
