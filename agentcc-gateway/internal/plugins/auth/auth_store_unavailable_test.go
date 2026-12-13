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

func TestAuthPluginMapsStoreUnavailableTo503RetryAfter(t *testing.T) {
	const rawKey = "sk-agentcc-pipeline-valid-key"
	ks := authpkg.NewKeyStore(config.AuthConfig{
		Enabled: true,
		Keys: []config.AuthKeyConfig{
			{Key: rawKey, Name: "valid-key"},
		},
	})
	ks.SetRevocationChecker(func(context.Context, string) (bool, error) {
		return false, errors.New("redis timeout")
	})

	plugin := New(ks, true)
	rc := &models.RequestContext{
		Metadata: map[string]string{
			"authorization": "Bearer " + rawKey,
		},
	}
	res := plugin.ProcessRequest(context.Background(), rc)
	if res.Error == nil {
		t.Fatal("expected error when revocation store is unavailable")
	}
	var apiErr *models.APIError
	if !errors.As(res.Error, &apiErr) {
		t.Fatalf("expected *models.APIError, got %T", res.Error)
	}
	if apiErr.Status != http.StatusServiceUnavailable {
		t.Fatalf("status = %d, want 503 (never 401)", apiErr.Status)
	}
	if apiErr.Code != "auth_store_unavailable" || apiErr.RetryAfter != "1" {
		t.Fatalf("apiErr = %+v, want code=auth_store_unavailable retryAfter=1", apiErr)
	}
}
