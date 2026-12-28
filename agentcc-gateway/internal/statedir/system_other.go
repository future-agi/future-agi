//go:build !(darwin || dragonfly || freebsd || illumos || linux || netbsd || openbsd)

package statedir

import (
	"errors"
	"os"
)

// lockFile refuses: without a lock that ends with the process, two gateways
// could share a folder.
func lockFile(*os.File) error {
	return errors.New("a state folder is not supported on this system")
}

func noSpaceLeft(error) bool {
	return false
}
