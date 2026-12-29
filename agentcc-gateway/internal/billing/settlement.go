package billing

import (
	"encoding/json"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"strconv"
)

// MarkLateID begins the Settlement.LateID of a call that is charged by its mark. When a
// settlement with another LateID had ended the hold, it gets no SettleResult.Late.
const MarkLateID = "mark-"

// Settlement kinds (managed-settlement-v1 "kind").
const (
	KindSpend = "spend"
	KindVoid  = "void"
)

// SettlementVersion is managed-settlement-v1's "v".
const SettlementVersion = "1"

// costSourceUnknown is written when the caller recorded no cost source: the
// record's cost_source is an enum, so it is never empty.
const costSourceUnknown = "unpriced"

// Settlement is one managed-settlement-v1 outbox record, built by its caller
// (the credits plugin from a request, or a caller outside the pipeline from
// its own struct). The Ledger sets Kind, and zeroes the amounts of a void.
type Settlement struct {
	// ManagedJournal is private crash evidence, never a second financial event.
	ManagedJournal map[string]OwnedAttempt `json:",omitempty"`
	// Private durable bindings are intentionally excluded from Fields/FieldMap.
	InclusiveBindings map[string]models.InclusiveIdentity `json:",omitempty"`
	// UnansweredMicros is OwnedAttempt.UnansweredMicros of the attempt that is
	// about to be sent, by its id. Private as well.
	UnansweredMicros map[string]int64 `json:",omitempty"`
	// LateID is set for a call that waited for its cost and is settled after its request
	// ended: a new id for each attempt to settle it. The ledger remembers it: the same
	// settlement sent again gets its first answer, any other one SettleResult.Late. The
	// record does not have it.
	LateID string `json:"-"` // it begins with MarkLateID for a call from finalcost.Marks
	// Marked: the call may have a mark (finalcost.Mark), which the settlement ends.
	Marked       bool `json:"marked,omitempty"`
	Kind         string
	RequestID    string
	GenerationID string
	OrgID        string
	APIKeyID     string
	// WorkspaceID is the validated internal-service workspace label only.
	// Empty is omitted in both durable JSON and the outbox wire contract.
	WorkspaceID string `json:"workspace_id,omitempty"`

	// IdempotencyKey is the validated service request header only.
	IdempotencyKey string `json:"idempotency_key,omitempty"`

	BilledMicros     int64
	UpstreamMicros   int64
	MarkupMicros     int64
	MarkupBps        int
	HoldMicros       int64
	LandedMicros     int64
	UpstreamFeeBps   int
	ProcessingFeeBps int

	ServedUpstreamProvider string
	// UpstreamKeyID is the key_hash of the per-org upstream key. Never the key.
	UpstreamKeyID string

	Model          string
	Provider       string
	EndpointID     string
	CostSource     string
	UsageEstimated bool
	Attempts       []AttemptSummary
	// Dimensional selects the v2 outbox contract. Nil keeps v1 byte-for-byte.
	Dimensional *DimensionalReceipt

	// Tool records (a managed tool call settled as managed spend with
	// product "tool") carry these additive fields; all are omitted when
	// Product is empty, so model records are unchanged.
	Product            string `json:"product,omitempty"`
	Dimension          string `json:"dimension,omitempty"`
	Quantity           string `json:"quantity,omitempty"`
	Unit               string `json:"unit,omitempty"`
	ChargeState        string `json:"charge_state,omitempty"`
	PlatformLossMicros int64  `json:"platform_loss_micros,omitempty"`

	CatalogSnapshotID string
	PolicyVersion     string
	AgentRunID        string
	AgentID           string
	TsMs              int64
}

// AttemptSummary is one entry of the record's compact attempts JSON.
type AttemptSummary struct {
	AttemptID      string `json:"attempt_id"`
	Kind           string `json:"kind"`
	Provider       string `json:"provider"`
	Model          string `json:"model"`
	CredentialType string `json:"credential_type"`
	UpstreamMicros int64  `json:"upstream_micros"`
	BilledMicros   int64  `json:"billed_micros"`
	Outcome        string `json:"outcome"`
}

// AsVoid is s as a void record: kind void and zero amounts. The hold it
// released is kept in hold_micros.
func (s Settlement) AsVoid() Settlement {
	s.Kind = KindVoid
	s.BilledMicros, s.UpstreamMicros, s.MarkupMicros, s.LandedMicros = 0, 0, 0, 0
	return s
}

// asSpend is s as a spend record.
func (s Settlement) asSpend() Settlement {
	s.Kind = KindSpend
	return s
}

// Fields returns the record exactly as XADD writes it: field, value pairs in
// a fixed order, every value a string (integers in decimal, usage_estimated
// "0" or "1", attempts compact JSON). Negative amounts are written as 0.
func (s Settlement) Fields() []string {
	costSource := s.CostSource
	if costSource == "" {
		costSource = costSourceUnknown
	}
	generationID := s.GenerationID
	if generationID == "" {
		generationID = s.RequestID
	}
	estimated := "0"
	if s.UsageEstimated {
		estimated = "1"
	}
	fields := []string{
		"v", SettlementVersion,
		"kind", s.Kind,
		"request_id", s.RequestID,
		"generation_id", generationID,
		"org_id", s.OrgID,
		"api_key_id", s.APIKeyID,
		"billed_micros", nonNeg(s.BilledMicros),
		"upstream_micros", nonNeg(s.UpstreamMicros),
		"markup_micros", nonNeg(s.MarkupMicros),
		"markup_bps", nonNeg(int64(s.MarkupBps)),
		"hold_micros", nonNeg(s.HoldMicros),
		"landed_micros", nonNeg(s.LandedMicros),
		"upstream_fee_bps", nonNeg(int64(s.UpstreamFeeBps)),
		"processing_fee_bps", nonNeg(int64(s.ProcessingFeeBps)),
		"served_upstream_provider", s.ServedUpstreamProvider,
		"upstream_key_id", s.UpstreamKeyID,
		"model", s.Model,
		"provider", s.Provider,
		"endpoint_id", s.EndpointID,
		"cost_source", costSource,
		"usage_estimated", estimated,
		"attempts", attemptsJSON(s.Attempts),
		"catalog_snapshot_id", s.CatalogSnapshotID,
		"policy_version", s.PolicyVersion,
		"agent_run_id", s.AgentRunID,
		"agent_id", s.AgentID,
		"ts_ms", nonNeg(s.TsMs),
	}
	if s.WorkspaceID != "" {
		fields = append(fields, "workspace_id", s.WorkspaceID)
	}
	if s.IdempotencyKey != "" {
		fields = append(fields, "idempotency_key", s.IdempotencyKey)
	}
	if s.Product != "" {
		// A tool record is the v2 contract's spend kind plus these fields; it
		// always carries the (line-less) receipt the v2 schema requires.
		fields = append(fields,
			"product", s.Product,
			"dimension", s.Dimension,
			"quantity", s.Quantity,
			"unit", s.Unit,
			"charge_state", s.ChargeState,
			"platform_loss_micros", nonNeg(s.PlatformLossMicros),
		)
		if s.Dimensional == nil {
			s.Dimensional = s.toolReceipt()
		}
	}
	if s.Dimensional != nil {
		// All sidecar values are scalars/slices, with no custom marshalers.
		data, _ := json.Marshal(s.Dimensional)
		fields[1] = "2"
		fields = append(fields, "dimensions", string(data))
	}
	return fields
}

// FieldMap is Fields as a map, the shape a stream entry reads back as.
func (s Settlement) FieldMap() map[string]string {
	f := s.Fields()
	out := make(map[string]string, len(f)/2)
	for i := 0; i+1 < len(f); i += 2 {
		out[f[i]] = f[i+1]
	}
	return out
}

func nonNeg(v int64) string {
	if v < 0 {
		v = 0
	}
	return strconv.FormatInt(v, 10)
}

// attemptsJSON is the compact attempts array; never null.
func attemptsJSON(a []AttemptSummary) string {
	if len(a) == 0 {
		return "[]"
	}
	out := make([]AttemptSummary, len(a))
	for i, s := range a {
		if s.UpstreamMicros < 0 {
			s.UpstreamMicros = 0
		}
		if s.BilledMicros < 0 {
			s.BilledMicros = 0
		}
		out[i] = s
	}
	b, err := json.Marshal(out)
	if err != nil {
		return "[]"
	}
	return string(b)
}

// ToolReceiptContract names the receipt of a tool record: it has no lines,
// because a tool's quantity and unit are fields of the record itself.
const ToolReceiptContract = "tool-v1"

// toolReceipt is the minimal v2 receipt of a tool record.
func (s Settlement) toolReceipt() *DimensionalReceipt {
	state := "measured"
	if s.UsageEstimated {
		state = "estimated_bound"
	}
	snapshot := s.CatalogSnapshotID
	if snapshot == "" {
		snapshot = "unversioned"
	}
	return &DimensionalReceipt{Contract: ToolReceiptContract, Model: s.Model, Endpoint: s.EndpointID, Snapshot: snapshot,
		State: state, Lines: []DimensionalLine{}}
}
