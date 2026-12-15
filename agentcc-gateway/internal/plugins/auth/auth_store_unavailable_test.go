package auth

import (
	"context"
	"errors"
	"net/http"
	"testing"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// When the revocation store cannot answer, a valid key gets 503 with
// Retry-After from the pipeline auth pass too, never a 401.
func TestAuthPluginMapsStoreUnavailableTo503RetryAfter(t *testing.T) {
	const rawKey = "sk-agentcc-pipeline-valid-key"
	ks := authpkg.NewKeyStore(config.AuthConfig{
		Enabled: true,
		Keys:    []config.AuthKeyConfig{{Key: rawKey, Name: "valid-key"}},
	})
	ks.SetRevocationChecker(func(context.Context, *authpkg.APIKey) (bool, error) {
		return false, errors.New("redis timeout")
	})

	res := New(ks, true).ProcessRequest(context.Background(), &models.RequestContext{
		Metadata: map[string]string{"authorization": "Bearer " + rawKey},
	})
	apiErr := res.Error
	if apiErr == nil {
		t.Fatal("valid key was admitted while the revocation store could not answer")
	}
	if apiErr.Status != http.StatusServiceUnavailable || apiErr.Code != "auth_store_unavailable" || apiErr.RetryAfter != "1" {
		t.Fatalf("apiErr = %d %q retry-after %q, want 503 auth_store_unavailable retry-after 1", apiErr.Status, apiErr.Code, apiErr.RetryAfter)
	}
}
