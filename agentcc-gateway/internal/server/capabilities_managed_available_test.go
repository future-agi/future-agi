package server

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/capabilities"
	"github.com/futureagi/agentcc-gateway/internal/capability"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// fetchCardJSON is a managed-resale tool card for the fetch capability on the
// fixture vendor echo-a ($0.001 a request).
const fetchCardJSON = `{"vendor":"echo-a","capability":"fetch","skus":[{"sku":"fetch.call","unit":"request","usd_per_unit":0.001,"free_on_failure":true,"max_units_per_call":10,"max_usd_per_call":0.05}],
"resale_status":"managed_partner","owner_price_pending":false,"resale_terms_ref":"test-fixture-echo-a","terms_url":"https://example.invalid/echo-a/terms",
"terms_checked_at":"2026-10-16","zdr_capable":true,"trains_on_input":"no","improvement_license":false,"regions":["us","eu"],"results_retention":"full",
"cacheable":"none","eval_export":"allowed","no_divert":false,"no_perf_disclosure":false,"no_benchmark":false}`

func managedAvailableOf(t *testing.T, srv *Server, key string) (bool, bool) {
	t.Helper()
	m := capMatrix(t, srv, "/v1/capabilities", key)
	for _, row := range m.Endpoints {
		if row.Endpoint != capabilities.EndpointFetch {
			continue
		}
		cell, ok := row.Providers["echo-a"]
		if !ok || cell.ManagedAvailable == nil {
			return false, false
		}
		return *cell.ManagedAvailable, true
	}
	return false, false
}

// RED: GET /v1/capabilities reports managed_available per tool vendor for the
// caller: true with the default switch and credit, false when the org switch is
// off or the org's credit does not cover the worst-case hold.
func TestV1CapabilitiesReportsManagedAvailablePerCaller(t *testing.T) {
	for _, tt := range []struct {
		name   string
		off    bool
		grant  int64
		wantOK bool
	}{
		{"default switch and credit", false, 5_000_000, true},
		{"org switch off", true, 5_000_000, false},
		{"no credit", false, 0, false},
	} {
		t.Run(tt.name, func(t *testing.T) {
			on, off := true, false
			orgCfg := &tenant.OrgConfig{Tools: &tenant.ToolsConfig{
				Capabilities: map[string]*tenant.ToolsCapabilityConfig{"fetch": {Enabled: &on}}}}
			if tt.off {
				orgCfg.Tools.Managed = &tenant.ToolsManagedConfig{Enabled: &off}
			}
			srv := newCapabilitiesTestGateway(t, orgCfg)
			cards, err := capability.CardsFromJSON([]byte(fetchCardJSON))
			if err != nil {
				t.Fatal(err)
			}
			reg := capability.NewRegistry()
			if err := reg.RegisterCapability("fetch", capability.Spec{Class: capability.ClassStatelessCrossVendor, EndpointType: capability.EchoEndpointType}); err != nil {
				t.Fatal(err)
			}
			if err := reg.Register("fetch", "echo-a", capability.EchoAdapter{}); err != nil {
				t.Fatal(err)
			}
			ledger := billing.NewMemoryLedger()
			if _, err := ledger.Grant(context.Background(), "org-m", billing.GrantPush{GrantedTotalMicros: tt.grant, Version: 1}); err != nil {
				t.Fatal(err)
			}
			core := capability.NewCore(capability.Options{Registry: reg, Cards: capability.NewStaticCards(cards...),
				Credentials: capability.ConfigCredentials{Operator: map[string]config.ProviderConfig{
					"echo-a": {BaseURL: "https://echo-a.example.com", Managed: true, APIKey: "fagi-test-echo-a"}}},
				Ledger: ledger, MarkupBps: 500})
			srv.SetCapabilityCore(core)
			t.Cleanup(capabilities.SetToolSource(core.ToolCells))

			got, present := managedAvailableOf(t, srv, capOrgKey)
			if !present {
				t.Fatal("the fetch/echo-a cell carries no managed_available")
			}
			if got != tt.wantOK {
				t.Fatalf("managed_available = %v, want %v", got, tt.wantOK)
			}
		})
	}
}
