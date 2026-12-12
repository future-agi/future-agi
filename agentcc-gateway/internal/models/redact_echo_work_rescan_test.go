//go:build echowork_rescan

package models

// With the test-only build tag echowork_rescan, the work-count gate runs on
// the rescanning mutant instead of the counted replacer, at 2 KB and 8 KB
// (its periodic run at 4 MB is about 1.8 * 10^13 loop steps), so
//
//	go test -tags echowork_rescan -run TestRedactSecretEchoesWorkIsLinearInTheInput
//
// fails: that is the gate's RED. No default build includes this file.
func init() {
	echoWorkGate.name = "rescan mutant"
	echoWorkGate.replace = redactSecretEchoesRescan
	echoWorkGate.small, echoWorkGate.large = 2<<10, 8<<10
}
