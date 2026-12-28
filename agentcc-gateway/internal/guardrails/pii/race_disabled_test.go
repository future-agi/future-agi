//go:build !race

package pii

// raceEnabled reports whether this test binary was built with -race.
const raceEnabled = false
