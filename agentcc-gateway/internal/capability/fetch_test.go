package capability

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// Pinning capabilities.fetch.defaults.vendors registers only the named
// adapters under the one fetch Spec; naming none that exists registers
// nothing; each vendor is registered once.
func TestRegisterConfiguredFetchPinnedVendors(t *testing.T) {
	cfg := &config.Config{Tools: config.ToolsConfig{Enabled: true}}
	pin := func(v ...interface{}) {
		cfg.Capabilities.PerCapability = map[string]config.CapabilityConfig{FetchCapability: {Defaults: map[string]interface{}{"vendors": v}}}
	}
	pin(JinaVendor)
	reg := NewRegistry()
	if err := RegisterConfigured(reg, cfg); err != nil {
		t.Fatal(err)
	}
	if got := reg.Vendors(FetchCapability); len(got) != 1 || got[0] != JinaVendor {
		t.Fatalf("vendors = %v", got)
	}
	if spec, _ := reg.Spec(FetchCapability); spec != fetchSpec {
		t.Fatalf("spec = %+v", spec)
	}
	pin("someone-else")
	reg2 := NewRegistry()
	if err := RegisterConfigured(reg2, cfg); err != nil || len(reg2.Capabilities()) != 0 {
		t.Fatalf("unknown vendor: err %v capabilities %v", err, reg2.Capabilities())
	}
	if err := registerFetch(reg, &config.Config{Capabilities: config.CapabilitiesConfig{PerCapability: map[string]config.CapabilityConfig{FetchCapability: {}}}}); err == nil {
		t.Fatal("a vendor registered twice")
	}
}
