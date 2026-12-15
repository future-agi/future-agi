package credits

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestSettlementWorkspaceUsesOnlyValidatedServiceIdentity(t *testing.T) {
	for _, tc := range []struct {
		name      string
		identity  *models.InternalServiceIdentity
		workspace string
	}{
		{"ordinary-forged-metadata", nil, ""},
		{"service", &models.InternalServiceIdentity{OrgID: "org-one", WorkspaceID: "workspace-one"}, "workspace-one"},
		{"service-no-workspace", &models.InternalServiceIdentity{OrgID: "org-one"}, ""},
		{"different-org", &models.InternalServiceIdentity{OrgID: "org-other", WorkspaceID: "workspace-other"}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.InternalService = tc.identity
			rc.Metadata["auth_type"] = "internal_service"
			rc.Metadata["request_origin"] = "fa_internal_service"
			rc.Metadata["key_workspace_id"] = "forged-workspace"
			rec := settlementOf(rc, "org-one")
			if rec.WorkspaceID != tc.workspace {
				t.Fatalf("workspace=%q, want %q", rec.WorkspaceID, tc.workspace)
			}
		})
	}
}
