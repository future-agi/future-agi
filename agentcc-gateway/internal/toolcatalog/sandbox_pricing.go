package toolcatalog

import "math"

// Canonical hosted sandbox pricing constants (USD).
//
// Compute is billed per allocated vCPU-second and GiB-second. Egress and
// persistent storage include monthly free allowances before metered billing.
const (
	HostedSandboxCPUUSDPerVCPUHour    = 0.048
	HostedSandboxCPUUSDPerVCPUSecond  = 0.00001333
	HostedSandboxRAMUSDPerGiBHour     = 0.015
	HostedSandboxRAMUSDPerGiBSecond   = 0.00000417
	HostedSandboxEgressUSDPerGB       = 0.16
	HostedSandboxEgressFreeGBPerMonth = 1.0
	HostedSandboxStorageUSDPerGBMonth = 0.13
	HostedSandboxStorageFreeGB        = 5.0

	// Reference 2 vCPU / 4 GiB container-hour rate (2 * 0.048 + 4 * 0.015 = 0.156),
	// matching the reference container shape used across sandboxes/*.json cards.
	HostedSandboxReferenceVCPUs            = 2.0
	HostedSandboxReferenceRAMGiB           = 4.0
	HostedSandboxReferenceContainerHourUSD = 0.156

	HostedSandboxSKUContainerHour = "futureagi.container_hour"
	HostedSandboxSKUVCPUSecond    = "futureagi.vcpu_second"
	HostedSandboxSKURAMGiBSecond  = "futureagi.ram_gib_second"
	HostedSandboxSKUEgressGB      = "futureagi.egress_gb"
)

// HostedSandboxPlan describes a published hosted sandbox plan tier.
type HostedSandboxPlan struct {
	ID                     string
	DisplayName            string
	MonthlyFeeUSD          float64
	OneTimeCreditUSD       float64
	MonthlyCreditUSD       float64
	IncludedUsageUSD       float64
	MaxSessionHours        int
	MaxSessionSeconds      int
	MaxConcurrentSandboxes int
}

// HostedSandboxFreePlan and HostedSandboxTeamPlan are the published hosted
// sandbox tiers.
var (
	HostedSandboxFreePlan = HostedSandboxPlan{
		ID:                     "free",
		DisplayName:            "Free",
		MonthlyFeeUSD:          0,
		OneTimeCreditUSD:       100,
		MonthlyCreditUSD:       10,
		IncludedUsageUSD:       0,
		MaxSessionHours:        1,
		MaxSessionSeconds:      3600,
		MaxConcurrentSandboxes: 10,
	}
	HostedSandboxTeamPlan = HostedSandboxPlan{
		ID:                     "team",
		DisplayName:            "Team",
		MonthlyFeeUSD:          99,
		OneTimeCreditUSD:       0,
		MonthlyCreditUSD:       99,
		IncludedUsageUSD:       99,
		MaxSessionHours:        24,
		MaxSessionSeconds:      86400,
		MaxConcurrentSandboxes: 100,
	}
)

// HostedSandboxPlans returns copies of the published hosted sandbox tiers in
// display order.
func HostedSandboxPlans() []HostedSandboxPlan {
	return []HostedSandboxPlan{HostedSandboxFreePlan, HostedSandboxTeamPlan}
}

// HostedSandboxUsage represents metered hosted sandbox consumption over a
// billing period.
type HostedSandboxUsage struct {
	VCPUHours       float64
	GiBHours        float64
	EgressGB        float64
	StorageGBMonths float64
}

// HostedSandboxCostBreakdown breaks down metered hosted sandbox spend in USD
// after free allowances.
type HostedSandboxCostBreakdown struct {
	CPUUSD     float64
	RAMUSD     float64
	EgressUSD  float64
	StorageUSD float64
	TotalUSD   float64
}

func clampNonNegative(v float64) float64 {
	if !(v > 0) || math.IsInf(v, 0) {
		return 0
	}
	return v
}

// HostedSandboxComputeUSD returns the metered CPU + RAM cost in USD for the
// given vCPU-hours and GiB-hours.
func HostedSandboxComputeUSD(vcpuHours, gibHours float64) float64 {
	return clampNonNegative(vcpuHours)*HostedSandboxCPUUSDPerVCPUHour +
		clampNonNegative(gibHours)*HostedSandboxRAMUSDPerGiBHour
}

// HostedSandboxEgressUSD returns the metered egress cost in USD after the
// monthly free allowance (first 1 GB/month free).
func HostedSandboxEgressUSD(egressGB float64) float64 {
	billable := clampNonNegative(egressGB) - HostedSandboxEgressFreeGBPerMonth
	if billable <= 0 {
		return 0
	}
	return billable * HostedSandboxEgressUSDPerGB
}

// HostedSandboxStorageUSD returns the metered persistent storage cost in USD
// after the free allowance (first 5 GB free).
func HostedSandboxStorageUSD(storageGBMonths float64) float64 {
	billable := clampNonNegative(storageGBMonths) - HostedSandboxStorageFreeGB
	if billable <= 0 {
		return 0
	}
	return billable * HostedSandboxStorageUSDPerGBMonth
}

// HostedSandboxUsageCost calculates the per-dimension and total metered USD
// cost for usage after free allowances.
func HostedSandboxUsageCost(usage HostedSandboxUsage) HostedSandboxCostBreakdown {
	cpu := clampNonNegative(usage.VCPUHours) * HostedSandboxCPUUSDPerVCPUHour
	ram := clampNonNegative(usage.GiBHours) * HostedSandboxRAMUSDPerGiBHour
	egress := HostedSandboxEgressUSD(usage.EgressGB)
	storage := HostedSandboxStorageUSD(usage.StorageGBMonths)
	return HostedSandboxCostBreakdown{
		CPUUSD:     cpu,
		RAMUSD:     ram,
		EgressUSD:  egress,
		StorageUSD: storage,
		TotalUSD:   cpu + ram + egress + storage,
	}
}
