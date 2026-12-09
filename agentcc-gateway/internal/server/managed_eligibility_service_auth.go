package server

import (
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// authorizeManagedEligibilityService is the service branch of ELIG's
// authorizeManagedEligibility(w, r, orgID) authorization seam. Compose it as:
//
//	if handled, allowed := s.authorizeManagedEligibilityService(w, r, orgID); handled {
//		return allowed
//	}
//	return s.checkAdminAuth(w, r)
//
// orgID is the route's org_id, never the body or header. The private principal
// exists only after internal-listener, digest, org and managed-mode validation.
// An ordinary admin credential keeps precisely the existing admin fallback.
// This file does not register a route or duplicate ELIG's handler.
func (s *Server) authorizeManagedEligibilityService(w http.ResponseWriter, r *http.Request, orgID string) (handled, allowed bool) {
	org, service := middleware.InternalServiceOrg(r.Context())
	if !service {
		return false, false
	}
	if org != orgID {
		w.Header().Set(models.HeaderDispatched, "false")
		models.WriteError(w, &models.APIError{
			Status: http.StatusForbidden, Type: models.ErrTypePermission,
			Code: "internal_service_org_mismatch", Message: "Internal service request refused",
		})
		return true, false
	}
	return true, true
}
