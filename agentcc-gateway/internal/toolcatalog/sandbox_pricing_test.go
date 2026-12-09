package toolcatalog

import (
	"math"
	"testing"
)

func almostEqual(a, b, tol float64) bool {
	return math.Abs(a-b) <= tol
}

func TestHostedSandboxPricingConstants(t *testing.T) {
	if HostedSandboxCPUUSDPerVCPUHour != 0.048 {
		t.Fatalf("CPU hourly rate = %v, want 0.048", HostedSandboxCPUUSDPerVCPUHour)
	}
	if HostedSandboxCPUUSDPerVCPUSecond != 0.00001333 {
		t.Fatalf("CPU per-second rate = %v, want 0.00001333", HostedSandboxCPUUSDPerVCPUSecond)
	}
	if !almostEqual(HostedSandboxCPUUSDPerVCPUHour/3600, HostedSandboxCPUUSDPerVCPUSecond, 1e-8) {
		t.Fatalf("CPU per-second rate %v inconsistent with hourly %v", HostedSandboxCPUUSDPerVCPUSecond, HostedSandboxCPUUSDPerVCPUHour)
	}

	if HostedSandboxRAMUSDPerGiBHour != 0.015 {
		t.Fatalf("RAM hourly rate = %v, want 0.015", HostedSandboxRAMUSDPerGiBHour)
	}
	if HostedSandboxRAMUSDPerGiBSecond != 0.00000417 {
		t.Fatalf("RAM per-second rate = %v, want 0.00000417", HostedSandboxRAMUSDPerGiBSecond)
	}
	if !almostEqual(HostedSandboxRAMUSDPerGiBHour/3600, HostedSandboxRAMUSDPerGiBSecond, 1e-8) {
		t.Fatalf("RAM per-second rate %v inconsistent with hourly %v", HostedSandboxRAMUSDPerGiBSecond, HostedSandboxRAMUSDPerGiBHour)
	}

	if HostedSandboxEgressUSDPerGB != 0.16 {
		t.Fatalf("Egress rate = %v, want 0.16", HostedSandboxEgressUSDPerGB)
	}
	if HostedSandboxEgressFreeGBPerMonth != 1.0 {
		t.Fatalf("Egress free allowance = %v, want 1.0", HostedSandboxEgressFreeGBPerMonth)
	}

	if HostedSandboxStorageUSDPerGBMonth != 0.13 {
		t.Fatalf("Storage rate = %v, want 0.13", HostedSandboxStorageUSDPerGBMonth)
	}
	if HostedSandboxStorageFreeGB != 5.0 {
		t.Fatalf("Storage free allowance = %v, want 5.0", HostedSandboxStorageFreeGB)
	}

	ref := HostedSandboxComputeUSD(HostedSandboxReferenceVCPUs, HostedSandboxReferenceRAMGiB)
	if !almostEqual(ref, HostedSandboxReferenceContainerHourUSD, 1e-9) {
		t.Fatalf("2 vCPU / 4 GiB compute = %v, want %v", ref, HostedSandboxReferenceContainerHourUSD)
	}
}

func TestHostedSandboxPlans(t *testing.T) {
	plans := HostedSandboxPlans()
	if len(plans) != 2 {
		t.Fatalf("len(HostedSandboxPlans()) = %d, want 2", len(plans))
	}

	free := plans[0]
	if free.ID != "free" || free.MonthlyFeeUSD != 0 || free.OneTimeCreditUSD != 100 || free.MonthlyCreditUSD != 10 ||
		free.MaxSessionHours != 1 || free.MaxSessionSeconds != 3600 || free.MaxConcurrentSandboxes != 10 {
		t.Fatalf("Free plan = %+v, want $0/mo, $100 one-time + $10/mo, 1h (3600s), 10 concurrent", free)
	}

	team := plans[1]
	if team.ID != "team" || team.MonthlyFeeUSD != 99 || team.IncludedUsageUSD != 99 || team.MonthlyCreditUSD != 99 ||
		team.MaxSessionHours != 24 || team.MaxSessionSeconds != 86400 || team.MaxConcurrentSandboxes != 100 {
		t.Fatalf("Team plan = %+v, want $99/mo ($99 usage included), 24h (86400s), 100 concurrent", team)
	}
}

func TestHostedSandboxCostAllowances(t *testing.T) {
	// Free allowances absorb egress up to 1 GB/month and storage up to 5 GB.
	if got := HostedSandboxEgressUSD(0); got != 0 {
		t.Fatalf("egress(0) = %v, want 0", got)
	}
	if got := HostedSandboxEgressUSD(1.0); got != 0 {
		t.Fatalf("egress(1 GB) = %v, want 0 (within free allowance)", got)
	}
	if got := HostedSandboxEgressUSD(2.5); !almostEqual(got, 0.24, 1e-9) {
		t.Fatalf("egress(2.5 GB) = %v, want 0.24", got)
	}
	if got := HostedSandboxEgressUSD(-5); got != 0 {
		t.Fatalf("egress(-5) = %v, want 0", got)
	}

	if got := HostedSandboxStorageUSD(0); got != 0 {
		t.Fatalf("storage(0) = %v, want 0", got)
	}
	if got := HostedSandboxStorageUSD(5.0); got != 0 {
		t.Fatalf("storage(5 GB) = %v, want 0 (within free allowance)", got)
	}
	if got := HostedSandboxStorageUSD(10.0); !almostEqual(got, 0.65, 1e-9) {
		t.Fatalf("storage(10 GB) = %v, want 0.65", got)
	}
	if got := HostedSandboxStorageUSD(-2); got != 0 {
		t.Fatalf("storage(-2) = %v, want 0", got)
	}

	// Reference workload: 2 vCPU / 4 GiB for 1 hour + 1 GB egress + 10 GB persistent storage.
	got := HostedSandboxUsageCost(HostedSandboxUsage{
		VCPUHours:       2,
		GiBHours:        4,
		EgressGB:        1,
		StorageGBMonths: 10,
	})
	if !almostEqual(got.CPUUSD, 0.096, 1e-9) ||
		!almostEqual(got.RAMUSD, 0.060, 1e-9) ||
		!almostEqual(got.EgressUSD, 0.0, 1e-9) ||
		!almostEqual(got.StorageUSD, 0.65, 1e-9) ||
		!almostEqual(got.TotalUSD, 0.806, 1e-9) {
		t.Fatalf("reference workload breakdown = %+v, want cpu=0.096 ram=0.060 egress=0 storage=0.65 total=0.806", got)
	}
}

func TestFutureAGISandboxSeedCardMatchesPricingConstants(t *testing.T) {
	cat := seedCatalog(t)
	card, ok := cat.Card("sandboxes", "futureagi")
	if !ok {
		t.Fatal("missing seed card sandboxes/futureagi")
	}
	if card.ResaleStatus != ResaleNative {
		t.Fatalf("resale_status = %q, want %q", card.ResaleStatus, ResaleNative)
	}
	if card.OwnerPricePending {
		t.Fatal("sandboxes/futureagi still has owner_price_pending=true")
	}

	wantSKUs := []struct {
		id   string
		unit string
		rate float64
	}{
		{HostedSandboxSKUContainerHour, UnitContainerHour, HostedSandboxReferenceContainerHourUSD},
		{HostedSandboxSKUVCPUSecond, "second", HostedSandboxCPUUSDPerVCPUSecond},
		{HostedSandboxSKURAMGiBSecond, "second", HostedSandboxRAMUSDPerGiBSecond},
		{HostedSandboxSKUEgressGB, "gb", HostedSandboxEgressUSDPerGB},
	}
	if len(card.SKUs) != len(wantSKUs) {
		t.Fatalf("len(SKUs) = %d, want %d", len(card.SKUs), len(wantSKUs))
	}
	for i, want := range wantSKUs {
		s, ok := card.SKU(want.id)
		if !ok {
			t.Fatalf("missing SKU %q on sandboxes/futureagi", want.id)
		}
		if card.SKUs[i].ID != want.id {
			t.Errorf("SKUs[%d].ID = %q, want %q", i, card.SKUs[i].ID, want.id)
		}
		if s.Unit != want.unit || s.USDPerUnit != want.rate {
			t.Errorf("SKU %q = (%s, %v), want (%s, %v)", want.id, s.Unit, s.USDPerUnit, want.unit, want.rate)
		}
	}

	// Verify reference container-hour rate sits below peer catalog cards.
	for _, peer := range []string{"e2b", "daytona", "modal", "runloop"} {
		other, ok := cat.Card("sandboxes", peer)
		if !ok {
			t.Fatalf("missing peer card sandboxes/%s", peer)
		}
		if !(card.SKUs[0].USDPerUnit < other.SKUs[0].USDPerUnit) {
			t.Errorf("futureagi container_hour (%v) is not below %s (%v)",
				card.SKUs[0].USDPerUnit, peer, other.SKUs[0].USDPerUnit)
		}
	}
}
