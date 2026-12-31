package server

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const maxManagedEligibilityBody = 64 << 10

const managedModelNotOffered = "managed_model_not_offered"

type managedEligibilityRequest struct {
	WorkspaceID *string
	Models      []string
}

type managedEligibilityResponse struct {
	OrgID       string            `json:"org_id"`
	WorkspaceID *string           `json:"workspace_id,omitempty"`
	Eligible    []string          `json:"eligible"`
	Refused     map[string]string `json:"refused"`
}

// authorizeManagedEligibility is the single authorization seam for this read
// route. Trusted service authorization can extend it without changing policy.
func (s *Server) authorizeManagedEligibility(w http.ResponseWriter, r *http.Request, orgID string) bool {
	if handled, allowed := s.authorizeManagedEligibilityService(w, r, orgID); handled {
		return allowed
	}
	return s.checkAdminAuth(w, r)
}

// handleInternalManagedEligibility is handleManagedEligibility on the main
// router of a gateway whose admin routes have their own listener. It serves
// only the trusted service credential, which exists on the internal listener
// alone; to any other caller, admin token included, the route is unknown.
func (s *Server) handleInternalManagedEligibility(w http.ResponseWriter, r *http.Request) {
	if !middleware.IsInternalService(r.Context()) {
		models.WriteError(w, models.ErrNotFound("not_found", s.router.unknownEndpointMessage(r.Method, r.URL.Path)))
		return
	}
	s.handleManagedEligibility(w, r)
}

// handleManagedEligibility reports org-level managed availability, not credit
// admission or a guarantee for a particular key, transcript or request policy.
// Workspace is echoed for the caller; OrgConfig has no workspace policy.
func (s *Server) handleManagedEligibility(w http.ResponseWriter, r *http.Request) {
	orgID := r.URL.Query().Get("org_id")
	if !s.authorizeManagedEligibility(w, r, orgID) {
		return
	}
	if orgID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_org_id", "org_id is required"))
		return
	}
	var org *tenant.OrgConfig
	if s.handlers.tenantStore != nil {
		org = s.handlers.tenantStore.Get(orgID)
	}
	if org == nil {
		models.WriteError(w, models.ErrNotFound("org_not_found", "organization not found"))
		return
	}
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxManagedEligibilityBody))
	if err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_request", "A JSON object of at most 64 KiB is required"))
		return
	}
	req, ok := decodeManagedEligibility(body)
	if !ok {
		models.WriteError(w, models.ErrBadRequest("invalid_request", "Expected models (1..100 strings, each 1..256 characters) and optional workspace_id string"))
		return
	}
	out := managedEligibilityResponse{
		OrgID: orgID, WorkspaceID: req.WorkspaceID,
		Eligible: []string{}, Refused: make(map[string]string),
	}
	seen := make(map[string]bool, len(req.Models))
	for _, model := range req.Models {
		if seen[model] {
			continue
		}
		seen[model] = true
		if code := s.handlers.managedEligibilityCode(r.Context(), orgID, model); code != "" {
			out.Refused[model] = code
		} else {
			out.Eligible = append(out.Eligible, model)
		}
	}
	writeJSON(w, http.StatusOK, out)
}

// decodeManagedEligibility accepts only the two exact field names, each once,
// and one complete object. Token decoding avoids encoding/json's implicit
// case-insensitive field matches and last-value-wins duplicate handling.
func decodeManagedEligibility(body []byte) (req managedEligibilityRequest, ok bool) {
	if !utf8.Valid(body) {
		return req, false
	}
	dec := json.NewDecoder(bytes.NewReader(body))
	if token, err := dec.Token(); err != nil || token != json.Delim('{') {
		return req, false
	}
	seen := make(map[string]bool, 2)
	for dec.More() {
		token, err := dec.Token()
		if err != nil {
			return req, false
		}
		field, isString := token.(string)
		if !isString || seen[field] {
			return req, false
		}
		seen[field] = true
		switch field {
		case "workspace_id":
			if err := dec.Decode(&req.WorkspaceID); err != nil || req.WorkspaceID == nil {
				return req, false
			}
		case "models":
			if err := dec.Decode(&req.Models); err != nil {
				return req, false
			}
		default:
			return req, false
		}
	}
	if token, err := dec.Token(); err != nil || token != json.Delim('}') {
		return req, false
	}
	if err := dec.Decode(new(any)); err != io.EOF {
		return req, false
	}
	if len(req.Models) < 1 || len(req.Models) > 100 {
		return req, false
	}
	for _, model := range req.Models {
		if n := utf8.RuneCountInString(model); n < 1 || n > 256 {
			return req, false
		}
	}
	return req, true
}
