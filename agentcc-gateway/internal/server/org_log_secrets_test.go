package server

import (
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Resolving the org's config registers its provider credentials on the
// request, so the error text recorded for it leaves them out.
func TestResolveOrgConfig_RecordedErrorsOmitOrgProviderKeys(t *testing.T) {
	const orgID = "org-log-secrets"
	providerKey := "org-provider-credential-" + strings.Repeat("3", 16)
	awsSecret := "org-aws-secret-" + strings.Repeat("4", 16)

	store := tenant.NewStore()
	store.Set(orgID, &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"anthropic": {APIKey: providerKey, Enabled: true},
			"bedrock":   {AWSAccessKeyID: "access-id", AWSSecretAccessKey: awsSecret, Enabled: true},
		},
	})
	h := &Handlers{tenantStore: store}

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata[tenant.MetadataKeyOrgID] = orgID

	if gotID, cfg := h.resolveOrgConfig(rc); gotID != orgID || cfg == nil {
		t.Fatalf("resolveOrgConfig = %q, %v", gotID, cfg != nil)
	}

	for name, secret := range map[string]string{"provider key": providerKey, "AWS secret": awsSecret} {
		err := &models.APIError{
			Status:  http.StatusUnauthorized,
			Type:    models.ErrTypeAuthentication,
			Code:    "provider_authentication_error",
			Message: "invalid credential: " + secret,
		}
		if got := rc.LoggedError(err); strings.Contains(got, secret) || !strings.Contains(got, "invalid credential") {
			t.Errorf("%s: logged error kept the credential or lost its detail", name)
		}
		if got := rc.RedactForLog(err.Message); strings.Contains(got, secret) {
			t.Errorf("%s: request-log message kept the credential", name)
		}
	}
}
