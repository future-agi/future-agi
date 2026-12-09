package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// ApprovalDecision is MCPApprovalDecision. The admin HTTP gate, not actor,
// authenticates the request; actor/note are bounded decision metadata only.
// An approve names ArgsHash, the args_hash of the arguments the person was
// shown; a deny needs none.
type ApprovalDecision struct {
	OrgID    string `json:"org_id"`
	Decision string `json:"decision"`
	Actor    string `json:"actor"`
	Note     string `json:"note,omitempty"`
	ArgsHash string `json:"args_hash,omitempty"`
}

func (d ApprovalDecision) Valid() bool {
	if d.ArgsHash != "" || d.Decision == "approve" {
		if !validArgsHash(d.ArgsHash) {
			return false
		}
	}
	return d.OrgID != "" && len(d.OrgID) <= 256 && !strings.ContainsAny(d.OrgID, "{}") && (d.Decision == "approve" || d.Decision == "deny") && strings.TrimSpace(d.Actor) != "" && len(d.Actor) <= 256 && len(d.Note) <= 1024
}

// validArgsHash is a lowercase hex SHA-256, as approvalHash writes one.
func validArgsHash(h string) bool {
	if len(h) != 64 {
		return false
	}
	for _, c := range h {
		if (c < '0' || c > '9') && (c < 'a' || c > 'f') {
			return false
		}
	}
	return true
}

// approveRefusal is why an approve must not be recorded, or nil: the
// console's own check, on the gateway. The approve must name the approval's
// args_hash (else the arguments shown were not the ones it binds), and the
// approval's review verdict must say its arguments are listed whole. An
// approval with no verdict (made before verdicts were kept) is not shown.
func approveRefusal(state approvalState, d ApprovalDecision) error {
	if d.ArgsHash != state.Record.ArgsHash {
		return ErrApprovalStale
	}
	switch state.Review {
	case reviewApprovable:
		return nil
	case reviewTooLarge:
		return ErrApprovalTooLarge
	default:
		return ErrApprovalNotShown
	}
}
func (m *ApprovalManager) Decide(ctx context.Context, id string, d ApprovalDecision) (ApprovalRecord, error) {
	if !d.Valid() {
		return ApprovalRecord{}, ErrApprovalInvalid
	}
	for attempt := 0; attempt < 8; attempt++ {
		state, raw, key, err := m.load(ctx, d.OrgID, id)
		if err != nil {
			return ApprovalRecord{}, err
		}
		if m.public(state).Status != "pending" {
			return ApprovalRecord{}, ErrApprovalConflict
		}
		if d.Decision == "approve" {
			if err := approveRefusal(state, d); err != nil {
				return ApprovalRecord{}, err
			}
		}
		state.Record.Status = "approved"
		if d.Decision == "deny" {
			state.Record.Status = "denied"
		}
		now := m.now().UTC()
		state.Record.DecidedAt = &now
		state.Record.DecidedBy = d.Actor
		state.Record.Note = d.Note
		next, _ := json.Marshal(state)
		ok, err := m.store.CompareSwap(ctx, key, raw, next, state.Record.ExpiresAt)
		if err != nil {
			return ApprovalRecord{}, ErrApprovalUnavailable
		}
		if ok {
			return state.Record, nil
		}
	}
	return ApprovalRecord{}, ErrApprovalConflict
}
func (m *ApprovalManager) List(ctx context.Context, org, status string) ([]ApprovalRecord, error) {
	if org == "" || len(org) > 256 || strings.ContainsAny(org, "{}") {
		return nil, ErrApprovalInvalid
	}
	switch status {
	case "", "pending", "approved", "denied", "expired", "used":
	default:
		return nil, ErrApprovalInvalid
	}
	if m == nil || m.store == nil {
		return nil, ErrApprovalUnavailable
	}
	// Keep the existing response bound, but apply it after status selection.
	// Bounded keyset pages avoid one unbounded Redis script and keep an older
	// pending approval reachable behind any number of later terminal rows.
	const limit = 1000
	out := []ApprovalRecord{}
	cursor := ""
	for {
		if ctx.Err() != nil {
			return nil, ErrApprovalUnavailable
		}
		rows, next, err := m.store.ListPage(ctx, approvalIndex(org), cursor, limit)
		if err != nil {
			return nil, ErrApprovalUnavailable
		}
		for _, raw := range rows {
			var state approvalState
			if json.Unmarshal(raw, &state) != nil || state.Record.OrgID != org {
				return nil, ErrApprovalUnavailable
			}
			rec := m.public(state)
			if status == "" || rec.Status == status {
				out = append(out, rec)
				if len(out) == limit {
					return out, nil
				}
			}
		}
		if next == "" {
			return out, nil
		}
		if next == cursor {
			return nil, ErrApprovalUnavailable
		}
		cursor = next // Even a page empty after filtering must advance.
	}
}

// ListPage is bounded before status filtering. Follow next even when no record
// on this page matches the filter; Redis remains the only source of records.
func (m *ApprovalManager) ListPage(ctx context.Context, org, status, cursor string, limit int) ([]ApprovalRecord, string, error) {
	if org == "" || len(org) > 256 || strings.ContainsAny(org, "{}") || limit < 1 || limit > 1000 {
		return nil, "", ErrApprovalInvalid
	}
	switch status {
	case "", "pending", "approved", "denied", "expired", "used":
	default:
		return nil, "", ErrApprovalInvalid
	}
	if m == nil || m.store == nil {
		return nil, "", ErrApprovalUnavailable
	}
	rows, next, err := m.store.ListPage(ctx, approvalIndex(org), cursor, limit)
	if errors.Is(err, redisstate.ErrApprovalCursor) {
		return nil, "", ErrApprovalInvalid
	}
	if err != nil {
		return nil, "", ErrApprovalUnavailable
	}
	out := []ApprovalRecord{}
	for _, raw := range rows {
		var state approvalState
		if json.Unmarshal(raw, &state) != nil || state.Record.OrgID != org {
			return nil, "", ErrApprovalUnavailable
		}
		rec := m.public(state)
		if status == "" || rec.Status == status {
			out = append(out, rec)
		}
	}
	return out, next, nil
}

// Get is for authenticated internal administrators on behalf of an org. It
// verifies the sealed ID's org before loading Redis; never a projection lookup.
func (m *ApprovalManager) Get(ctx context.Context, org, id string) (ApprovalRecord, error) {
	if org == "" || len(org) > 256 || strings.ContainsAny(org, "{}") {
		return ApprovalRecord{}, ErrApprovalInvalid
	}
	state, _, _, err := m.load(ctx, org, id)
	if err != nil {
		return ApprovalRecord{}, err
	}
	return m.public(state), nil
}
func (m *ApprovalManager) Poll(ctx context.Context, id string, p Principal, vs string) (ApprovalRecord, error) {
	if !validApprovalPrincipal(p) {
		return ApprovalRecord{}, ErrApprovalNotFound
	}
	state, _, _, err := m.load(ctx, p.OrgID, id)
	if err != nil {
		return ApprovalRecord{}, err
	}
	if state.Owner != approvalOwner(p) || state.Record.VirtualServerID != vs {
		return ApprovalRecord{}, ErrApprovalNotFound
	}
	return m.public(state), nil
}

// Late-bound admin/poll seam: the executable installs one provider shared by
// hooks and routes, even when its Redis client is unavailable.
type ApprovalService interface {
	Approvals
	List(context.Context, string, string) ([]ApprovalRecord, error)
	ListPage(context.Context, string, string, string, int) ([]ApprovalRecord, string, error)
	Get(context.Context, string, string) (ApprovalRecord, error)
	Decide(context.Context, string, ApprovalDecision) (ApprovalRecord, error)
	Poll(context.Context, string, Principal, string) (ApprovalRecord, error)
}

func (s *Server) ApprovalService() ApprovalService {
	service, _ := s.Deps().Approvals.(ApprovalService)
	return service
}
