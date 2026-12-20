package config

import "os"

// EnvAllowTestConnectors admits test-only connector apps: records whose
// lifecycle status is test, such as staging's two mock apps. Only the value 1
// admits them; unset, empty or any other value leaves them refused (the
// gateway does not start on a catalog directory that holds one). Like the
// other AGENTCC_* switches it is operator-owned: no YAML, org or request
// setting reaches it. It is for a staging gateway only: no file under the
// repository's deploy trees sets it, and a test guards that.
const EnvAllowTestConnectors = "AGENTCC_ALLOW_TEST_CONNECTORS"

// AllowTestConnectors reports whether EnvAllowTestConnectors is exactly 1.
func AllowTestConnectors() bool {
	return os.Getenv(EnvAllowTestConnectors) == "1"
}
