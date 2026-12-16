package models

// AdmissionChoices selects one branch of the real admission chain. These
// values are server-owned, never decoded from a request body or metadata.
type AdmissionChoices struct {
	PolicyVariant string
	OrgTier       string
	GlobalTier    string
}

// AdmissionDryRun marks a synthetic policy probe. Execution, billing and
// telemetry must not run for it. The routing stages report alternatives as
// they encounter them, so the caller can explore all reachable branches
// without reproducing routing order or model resolution.
//
// The mark lives in RequestFlags: snapshots and async clones preserve it,
// and Release clears it with the other flags before returning to the pool.
type AdmissionDryRun struct {
	Choices        AdmissionChoices
	PolicyVariants []string
	OrgTiers       []string
	GlobalTiers    []string
}
