package server

import (
	"context"
	"encoding/json"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/credits"
)

type orgCreditsGrantedRequest struct {
	GrantedTotalMicros int64 `json:"granted_total_micros"`
	GrantedMicros      int64 `json:"granted_micros"`
	Version            int64 `json:"version"`
}

// SetOrgCreditSyncStore attaches the shared monotonic org credit store (OME-2226).
func (s *Server) SetOrgCreditSyncStore(store *credits.OrgCreditSyncStore) {
	s.orgCreditSync = store
}

func (s *Server) registerCreditsAdminRoutes(router *Router) {
	router.Handle("GET", "/-/orgs/{org_id}/credits", s.handleOrgCreditsSnapshot)
	router.Handle("PUT", "/-/orgs/{org_id}/credits/granted", s.handleOrgCreditsGrantedPush)
}

func (s *Server) handleOrgCreditsSnapshot(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	orgID := r.URL.Query().Get("org_id")
	if orgID == "" {
		orgID = r.PathValue("org_id")
	}
	if orgID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_org_id", "org_id is required"))
		return
	}
	if s.orgCreditSync == nil {
		s.orgCreditSync = credits.NewOrgCreditSyncStore(nil)
	}
	snap, err := s.orgCreditSync.Snapshot(r.Context(), orgID)
	if err != nil {
		models.WriteError(w, models.ErrInternal(err.Error()))
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(snap)
}

func (s *Server) handleOrgCreditsGrantedPush(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	orgID := r.URL.Query().Get("org_id")
	if orgID == "" {
		orgID = r.PathValue("org_id")
	}
	if orgID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_org_id", "org_id is required"))
		return
	}
	var req orgCreditsGrantedRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON: "+err.Error()))
		return
	}
	granted := req.GrantedTotalMicros
	if granted == 0 && req.GrantedMicros > 0 {
		granted = req.GrantedMicros
	}
	if granted < 0 || req.Version < 0 {
		models.WriteError(w, models.ErrBadRequest("invalid_credits", "granted_total_micros and version must be non-negative"))
		return
	}
	if s.orgCreditSync == nil {
		s.orgCreditSync = credits.NewOrgCreditSyncStore(nil)
	}
	snap, applied, err := s.orgCreditSync.ApplyGrantedPush(r.Context(), orgID, granted, req.Version)
	if err != nil {
		models.WriteError(w, models.ErrInternal(err.Error()))
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(map[string]any{
		"org_id":           snap.OrgID,
		"applied":          applied,
		"granted_micros":   snap.GrantedMicros,
		"spent_micros":     snap.SpentMicros,
		"held_micros":      snap.HeldMicros,
		"available_micros": snap.AvailableMicros,
		"version":          snap.Version,
	})
}

// orgCreditMCPAdapter bridges OrgCreditSyncStore to mcp.BillingLedgerClient so
// MCP tool settlements debit/release holds through the shared credit store.
type orgCreditMCPAdapter struct {
	store *credits.OrgCreditSyncStore
}

func (a *orgCreditMCPAdapter) Settle(ctx context.Context, orgID, holdID string, billedMicros int64) error {
	if a == nil || a.store == nil {
		return nil
	}
	_ = a.store.Settle(ctx, orgID, holdID, billedMicros)
	return nil
}

func (a *orgCreditMCPAdapter) Void(ctx context.Context, orgID, holdID string) error {
	if a == nil || a.store == nil {
		return nil
	}
	_ = a.store.Settle(ctx, orgID, holdID, 0)
	return nil
}
