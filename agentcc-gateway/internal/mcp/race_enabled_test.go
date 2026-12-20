//go:build race

package mcp

// raceSlowdown scales the stdio tests' timing budgets. Every stdio fixture is
// this test binary run again, and a -race binary starts slowly: decompressing
// the embedded connector catalog at init (catalog/connectors) takes about
// 0.5 s under the race detector against 0.05 s without it, and seconds on a
// loaded CI runner. Its JSON encoding of a large message is as much slower.
const raceSlowdown = 10
