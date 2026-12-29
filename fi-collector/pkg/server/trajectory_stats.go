package server

import (
	"sync/atomic"

	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
)

// trajectoryCounters are cumulative since the process started. They are
// reported only while the trajectory store is wired (TrajectoryStats), so a
// collector with dedup off serves the same /healthz body as before.
type trajectoryCounters struct {
	// extractedSpans: spans the converter extracted into pointer rows and
	// handed to a drain (the denominator of the inline fallback rate).
	extractedSpans atomic.Int64
	// Extracted spans that were stored inline after all, by reason.
	inlineGateClosed    atomic.Int64 // the gate closed between conversion and drain
	inlineItemsFailed   atomic.Int64 // the trajectory_items insert failed
	inlineSchemaRefused atomic.Int64 // spans refused a pointer column; resent inline
	inlineDeadLettered  atomic.Int64 // dead-lettered as their inline copy
	// itemsInsertFailures: failed trajectory_items inserts (drains).
	itemsInsertFailures atomic.Int64
	// spansSchemaRefusals: drains whose pointer rows the spans table refused.
	spansSchemaRefusals atomic.Int64
}

// TrajectoryStats is the /healthz "trajectory" section: cumulative counters
// since the process started, which an operator report turns into rates by
// differencing two scrapes of the same pod.
type TrajectoryStats struct {
	// Mode is the configured dedup mode (canary or on).
	Mode string `json:"mode"`
	// Gate is the dedup gate's last verdict: open, closed, unknown, or
	// absent when no gate is installed (dedup never runs).
	Gate       string `json:"gate"`
	GateReason string `json:"gate_reason,omitempty"`
	// ExtractedSpans: spans extracted into pointer rows and handed to a
	// drain. InlineFallbackSpans: how many of them were stored inline after
	// all, by reason.
	ExtractedSpans      int64            `json:"extracted_spans"`
	InlineFallbackSpans map[string]int64 `json:"inline_fallback_spans"`
	ItemsInsertFailures int64            `json:"items_insert_failures"`
	SpansSchemaRefusals int64            `json:"spans_schema_refusals"`
	// SentinelNameSpans: dedup spans stored inline because a producer
	// attribute carries a trajectory sentinel's name.
	SentinelNameSpans int64 `json:"sentinel_name_spans"`
	// Seen is the seen store's counters (absent without a seen store).
	Seen *trajectory.SeenStats `json:"seen,omitempty"`
}

// gateStater is implemented by trajectory.Gate.
type gateStater interface {
	State() (trajectory.GateState, string)
}

// TrajectoryStats reports the trajectory store's counters. ok is false when
// the store is not wired (dedup off), and the section is then left out of
// /healthz.
func (s *Server) TrajectoryStats() (stats TrajectoryStats, ok bool) {
	if !s.trajCfg.Active() {
		return TrajectoryStats{}, false
	}
	stats = TrajectoryStats{
		Mode:           string(s.trajCfg.Mode),
		Gate:           "absent",
		ExtractedSpans: s.trajStats.extractedSpans.Load(),
		InlineFallbackSpans: map[string]int64{
			"gate_closed":    s.trajStats.inlineGateClosed.Load(),
			"items_failed":   s.trajStats.inlineItemsFailed.Load(),
			"schema_refused": s.trajStats.inlineSchemaRefused.Load(),
			"dead_lettered":  s.trajStats.inlineDeadLettered.Load(),
		},
		ItemsInsertFailures: s.trajStats.itemsInsertFailures.Load(),
		SpansSchemaRefusals: s.trajStats.spansSchemaRefusals.Load(),
		SentinelNameSpans:   s.trajSentinelNameSpans.Load(),
	}
	if s.trajGate != nil {
		if g, isGate := s.trajGate.(gateStater); isGate {
			state, reason := g.State()
			stats.Gate, stats.GateReason = state.String(), reason
		} else {
			stats.Gate = "installed"
		}
	}
	if s.trajSeen != nil {
		seen := s.trajSeen.Stats()
		stats.Seen = &seen
	}
	return stats, true
}
