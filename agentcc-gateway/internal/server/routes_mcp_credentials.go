package server

import (
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/vendors/enduser"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// registerMCPCredentialsRoutes registers POST /-/mcp/credentials/purge (the
// admin token): Django calls it when a user disconnects an account or a
// credential is revoked, and the gateway drops the cached upstream tokens of
// that server in that org, of one user, or of every user and the org's
// shared account (no user_id), so the next call asks Django again.
// With revision (a shared static credential's grant revision, no user_id) it
// instead revokes the org's pushed grants of that server at or below it, on
// every replica, and leaves personal grants and newer pushed grants alone.
// With disconnected it also ends the webhook secrets of that person's account;
// without a user_id those of the org's connection that are no longer live end.
// Answer: {"purged": n}.
func (s *Server) registerMCPCredentialsRoutes(router *Router) {
	router.Handle("POST", "/-/mcp/credentials/purge", func(w http.ResponseWriter, r *http.Request) {
		if !s.checkAdminAuth(w, r) {
			return
		}
		var req struct {
			OrgID  string `json:"org_id"`
			UserID string `json:"user_id"`
			// EndUserID names one end user of the org (hosted connect): that
			// end user's slot only, exclusive with user_id and revision.
			EndUserID string `json:"end_user_id"`
			ServerID  string `json:"server_id"`
			Revision  int64  `json:"revision"`
			// Disconnected: the account named is gone, not only its cached
			// token, so its webhooks end too.
			Disconnected bool `json:"disconnected"`
		}
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, mcpAdminMaxBody)).Decode(&req); err != nil {
			models.WriteError(w, models.ErrBadRequest("invalid_json", "invalid request body"))
			return
		}
		switch {
		case req.OrgID == "":
			models.WriteError(w, models.ErrBadRequest("missing_org_id", "org_id is required"))
			return
		case req.ServerID == "":
			models.WriteError(w, models.ErrBadRequest("missing_server_id", "server_id is required"))
			return
		case req.Revision < 0 || (req.Revision > 0 && req.UserID != ""):
			models.WriteError(w, models.ErrBadRequest("invalid_revision", "revision is a positive shared grant revision and names no user_id"))
			return
		}
		if strings.HasPrefix(req.UserID, "eu:") {
			// The end-user slot is reachable only through end_user_id, with its
			// exclusivity and shape rules; a member id holds no ':'.
			models.WriteError(w, models.ErrBadRequest("invalid_id", "user_id is not a valid user id"))
			return
		}
		if req.EndUserID != "" {
			switch {
			case req.UserID != "" || req.Revision != 0:
				models.WriteError(w, models.ErrBadRequest("invalid_end_user", "end_user_id names no user_id and no revision"))
				return
			case !enduser.ValidID(req.EndUserID):
				models.WriteError(w, models.ErrBadRequest("invalid_id", "end_user_id is not a valid end user id"))
				return
			}
			// The resolver's slot for one end user; a member id holds no ':'.
			req.UserID = "eu:" + req.EndUserID
		}
		purged := 0
		if req.Revision > 0 {
			var revoker mcp.PushedGrantRevoker
			if s.mcp != nil {
				revoker, _ = s.mcp.Deps().CredentialResolver.(mcp.PushedGrantRevoker)
			}
			if revoker == nil {
				// A legacy purge cannot install a distributed revision fence.
				// Never let Django clear its durable obligation on that basis.
				models.WriteError(w, &models.APIError{
					Status: http.StatusNotImplemented, Type: models.ErrTypeServer,
					Code:    "revision_revocation_unsupported",
					Message: "this replica cannot revoke pushed grant revisions; retain the obligation and retry a capable replica",
				})
				return
			}
			err := revoker.RevokePushedGrants(r.Context(), req.OrgID, req.ServerID, req.Revision)
			if errors.Is(err, mcp.ErrInvalidCredentialKey) {
				models.WriteError(w, models.ErrBadRequest("invalid_id", "org_id or server_id is not a valid id"))
				return
			}
			if err != nil {
				slog.Warn("mcp pushed grant revocation failed", "org", req.OrgID, "server", req.ServerID, "error", err)
				models.WriteError(w, models.ErrServiceUnavailable("the pushed grant could not be revoked; retry"))
				return
			}
		} else if m := s.mcp; m != nil {
			if p, ok := m.Deps().CredentialResolver.(mcp.CredentialPurger); ok {
				n, err := p.PurgeCredentials(r.Context(), req.OrgID, req.UserID, req.ServerID)
				if errors.Is(err, mcp.ErrInvalidCredentialKey) {
					models.WriteError(w, models.ErrBadRequest("invalid_id", "org_id, user_id or server_id is not a valid id"))
					return
				}
				if err != nil {
					slog.Warn("mcp credential purge failed", "org", req.OrgID, "server", req.ServerID, "error", err)
					models.WriteError(w, models.ErrServiceUnavailable("the cached credentials could not be purged; retry"))
					return
				}
				purged = n
			}
		}
		if err := s.forgetWebhookSecrets(r, req.OrgID, req.ServerID, req.UserID, req.Disconnected); err != nil {
			slog.Warn("connector webhook secrets not forgotten", "org", req.OrgID, "server", req.ServerID, "error", err)
			models.WriteError(w, models.ErrServiceUnavailable("the webhook secrets could not be removed; retry"))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		_ = json.NewEncoder(w).Encode(map[string]int{"purged": purged})
	})
}
