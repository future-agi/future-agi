package server

import (
	"context"

	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
)

// admissionCapLedgerStatus reports whether this gateway's durable admission-cap
// spend ledger is "ready", "absent", or "unavailable".
func (s *Server) hasCapBudgetPlugin() bool {
	if s == nil || s.engine == nil {
		return false
	}
	_, ok := s.engine.Plugin("budget").(*capbudget.Plugin)
	return ok
}

func (s *Server) admissionCapLedgerStatus(ctx context.Context) string {
	if s == nil || s.engine == nil {
		return capbudget.CapLedgerAbsent
	}
	bp, _ := s.engine.Plugin("budget").(*capbudget.Plugin)
	if bp == nil {
		return capbudget.CapLedgerAbsent
	}
	status := bp.CapLedgerStatus(ctx)
	if status == capbudget.CapLedgerAbsent && s.redisConfigured {
		return capbudget.CapLedgerUnavailable
	}
	return status
}
