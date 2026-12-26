//go:build !race

package mcp

// raceSlowdown scales the stdio tests' timing budgets; see race_enabled_test.go.
const raceSlowdown = 1
