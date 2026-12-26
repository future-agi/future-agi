package server

import (
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Confirm translated-route provider errors run through providerFailure,
// attribute the provider and org credential source, and redact recorded keys.
func TestTranslatedRouteProviderFailureRedactsOrgKey(t *testing.T) {
	const orgKey = "org-translated-key-918273645"
	models.AddConfigSecrets(orgKey)

	rc := &models.RequestContext{
		Provider:         "openai",
		CredentialSource: credentialOrg,
	}
	rawErr := models.ErrUpstreamProvider(
		http.StatusUnauthorized,
		"upstream rejected "+orgKey+" on translated route",
	)
	out := providerFailure(rc, rawErr)
	apiErr, ok := out.(*models.APIError)
	if !ok {
		t.Fatalf("expected *models.APIError, got %T", out)
	}
	meta, ok := apiErr.Metadata.(map[string]any)
	if !ok {
		t.Fatalf("expected map[string]any metadata, got %T", apiErr.Metadata)
	}
	if meta["provider"] != "openai" {
		t.Errorf("metadata.provider = %v, want %q", meta["provider"], "openai")
	}
	if strings.Contains(apiErr.Message, orgKey) {
		t.Errorf("providerFailure Message leaked org credential: %q", apiErr.Message)
	}
	if pm, _ := meta["provider_message"].(string); strings.Contains(pm, orgKey) {
		t.Errorf("providerFailure provider_message leaked org credential: %q", pm)
	}
}
