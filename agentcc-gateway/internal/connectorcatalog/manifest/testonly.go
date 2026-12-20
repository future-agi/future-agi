package manifest

// StatusTest is the lifecycle status of a test-only record: an app or a
// provider that exists only so a staging environment has something to connect
// that never reaches a real vendor (the mock connectors). Loaders refuse such
// a record unless the operator allows it (AGENTCC_ALLOW_TEST_CONNECTORS=1),
// and the embedded catalog never holds one.
const StatusTest = "test"

// TestOnly names every test-only record of the catalog, apps first and then
// providers, each in id order: "app <id>" and "provider <app>/<id>". It is
// empty for a catalog with none.
func TestOnly(cat *Catalog) []string {
	var out []string
	for _, a := range cat.Apps {
		if a.Lifecycle.Status == StatusTest {
			out = append(out, "app "+a.ID)
		}
	}
	for _, a := range cat.Apps {
		for _, p := range a.Providers {
			if p.Lifecycle.Status == StatusTest {
				out = append(out, "provider "+a.ID+"/"+p.ID)
			}
		}
	}
	return out
}
