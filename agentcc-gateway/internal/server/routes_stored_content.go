package server

import (
	"errors"
	"log/slog"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// registerStoredContentRoutes registers the removal of what the gateway keeps
// for one organization.
func (s *Server) registerStoredContentRoutes(router *Router) {
	router.Handle("DELETE", "/-/orgs/{org_id}/stored-content", s.handleRemoveStoredContent)
}

// removedContentView is the answer to a removal that is complete.
type removedContentView struct {
	OrgID     string `json:"org_id"`
	Files     int    `json:"files"`
	Responses int    `json:"responses"`
	// DamagedLeft counts the damaged records in the state folder that do not
	// say whose they are.
	DamagedLeft int `json:"damaged_left"`
	// Expiring names what stays until it expires, within 24 hours.
	Expiring []string `json:"expiring,omitempty"`
}

// handleRemoveStoredContent serves DELETE /-/orgs/{org_id}/stored-content
// (admin): it removes the organization's uploaded files and stored responses.
// The control plane calls it when an organization is erased. It answers 200
// only when none is left; after another answer the call can be repeated.
func (s *Server) handleRemoveStoredContent(w http.ResponseWriter, r *http.Request) {
	orgID := s.creditsOrgID(w, r)
	if orgID == "" {
		return
	}
	files, damagedFiles, filesErr := s.handlers.fileStore.RemoveOrg(orgID)
	responses, damagedResponses, responsesErr := s.handlers.responsesStore.RemoveOrg(orgID)
	if err := errors.Join(filesErr, responsesErr); err != nil {
		slog.Error("the stored content of an organization was not removed completely", "org_id", orgID, "files", files, "responses", responses, "error", err)
		models.WriteError(w, models.ErrServiceUnavailable("the organization's stored content was not removed completely; try again"))
		return
	}
	slog.Info("removed the stored content of an organization", "org_id", orgID, "files", files, "responses", responses)
	view := removedContentView{OrgID: orgID, Files: files, Responses: responses, DamagedLeft: damagedFiles + damagedResponses}
	if s.handlers.responsesStore.Shared() {
		view.Expiring = []string{"responses"}
	}
	writeJSON(w, http.StatusOK, view)
}
