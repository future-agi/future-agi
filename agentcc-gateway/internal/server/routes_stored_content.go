package server

import (
	"fmt"
	"log/slog"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// registerStoredContentRoutes registers the removal of what the gateway keeps
// for one organization.
func (s *Server) registerStoredContentRoutes(router *Router) {
	router.Handle("DELETE", "/-/orgs/{org_id}/stored-content", s.handleRemoveStoredContent)
	router.Handle("POST", "/-/orgs/{org_id}/stored-content/resume", s.handleResumeStoredContent)
}

// Why handleRemoveStoredContent refuses (error.code). The control plane tells
// its operator what to do by them.
const (
	codeStateFolderNotInUse   = "state_folder_not_in_use"
	codeStateFolderLeftBehind = "state_folder_left_behind"
	codeStoredContentLeft     = "stored_content_left"
)

// removedContentView is the answer to a removal that is complete.
type removedContentView struct {
	OrgID     string `json:"org_id"`
	Files     int    `json:"files"`
	Responses int    `json:"responses"`
	// TriggerEvents counts the events of its connector triggers that were not
	// delivered yet.
	TriggerEvents int `json:"trigger_events"`
	// DamagedLeft counts the damaged records in the state folder that do not
	// say whose they are.
	DamagedLeft int `json:"damaged_left"`
	// Expiring names what stays until it expires, within 24 hours.
	Expiring []string `json:"expiring,omitempty"`
}

// handleRemoveStoredContent serves DELETE /-/orgs/{org_id}/stored-content
// (admin): it removes the organization's uploaded files and stored responses,
// and takes no new ones of it for an hour, but responses in Redis, which expire
// there. It also removes the organization's connector triggers with the events
// that are not delivered yet. The control plane calls it when an organization is
// erased. It answers 200 only when none is left; after another answer the call
// can be repeated.
func (s *Server) handleRemoveStoredContent(w http.ResponseWriter, r *http.Request) {
	orgID := s.creditsOrgID(w, r)
	if orgID == "" {
		return
	}
	refuse := func(code, message string) {
		slog.Error("the stored content of an organization was not removed", "org_id", orgID, "code", code, "reason", message)
		models.WriteError(w, &models.APIError{Status: http.StatusServiceUnavailable, Type: models.ErrTypeServer, Code: code, Message: message})
	}
	damaged, code, reason := s.unusedStateDir(orgID)
	if code != "" {
		refuse(code, reason)
		return
	}
	if err := s.refuseStoredContent(orgID, true); err != nil {
		refuse(codeStoredContentLeft, fmt.Sprintf("removed nothing: %v", err))
		return
	}
	files, damagedFiles, err := s.handlers.fileStore.RemoveOrg(orgID)
	responses, damagedResponses := 0, 0
	if err == nil {
		responses, damagedResponses, err = s.handlers.responsesStore.RemoveOrg(orgID)
	}
	events := 0
	if err == nil {
		events, err = s.connectorTriggers.RemoveOrg(r.Context(), orgID)
	}
	if err != nil {
		refuse(codeStoredContentLeft, fmt.Sprintf("removed %d files and %d responses, and could not remove all: %v", files, responses, err))
		return
	}
	slog.Info("removed the stored content of an organization", "org_id", orgID, "files", files, "responses", responses, "trigger_events", events)
	view := removedContentView{OrgID: orgID, Files: files, Responses: responses, TriggerEvents: events, DamagedLeft: damaged + damagedFiles + damagedResponses}
	if s.handlers.responsesStore.Shared() {
		view.Expiring = []string{"responses"}
	}
	writeJSON(w, http.StatusOK, view)
}

// handleResumeStoredContent serves POST
// /-/orgs/{org_id}/stored-content/resume (admin): the gateway takes files
// and responses of the organization again. The control plane calls it when the
// erase did not happen after all.
func (s *Server) handleResumeStoredContent(w http.ResponseWriter, r *http.Request) {
	orgID := s.creditsOrgID(w, r)
	if orgID == "" {
		return
	}
	if err := s.refuseStoredContent(orgID, false); err != nil {
		models.WriteError(w, &models.APIError{Status: http.StatusServiceUnavailable, Type: models.ErrTypeServer, Code: "store_unavailable", Message: err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, map[string]string{"org_id": orgID})
}

func (s *Server) refuseStoredContent(orgID string, refuse bool) error {
	s.handlers.responsesStore.RefuseOrg(orgID, refuse)
	return s.handlers.fileStore.RefuseOrg(orgID, refuse)
}

// unusedStateDir looks after a state folder that is set and that this gateway
// does not use. Its records come back when a gateway uses it again, so code and
// reason say why the removal cannot be complete. Another gateway may hold the
// folder: it is only read here. damaged counts the records there that do not say
// whose they are.
func (s *Server) unusedStateDir(orgID string) (damaged int, code, reason string) {
	if s.cfg == nil || s.cfg.StateDir.Path == "" || s.stateDirUsed {
		return 0, "", ""
	}
	path := s.cfg.StateDir.Path
	if !s.handlers.fileStore.Shared() {
		return 0, codeStateFolderNotInUse, fmt.Sprintf("the gateway could not use its state folder %s when it started; its log says why. "+
			"The organization's files can still be there: start the gateway again when it can use the folder, "+
			"or remove them with the command in the gateway's README (State without Redis)", path)
	}
	records, damaged, err := statedir.RecordsOf(path, orgID, filesStateDir, responsesStateDir)
	if err != nil {
		return 0, codeStateFolderNotInUse, fmt.Sprintf("the state folder %s, which the gateway does not use with Redis, cannot be looked through: %v", path, err)
	}
	if records > 0 {
		return 0, codeStateFolderLeftBehind, fmt.Sprintf("the state folder %s, which the gateway does not use with Redis, still holds %d records of the organization. "+
			"Remove them with the command in the gateway's README (State without Redis), then call this again", path, records)
	}
	return damaged, "", ""
}
