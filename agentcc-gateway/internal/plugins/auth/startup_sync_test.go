package auth

import (
	"context"
	"net/http"
	"testing"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

func TestPluginBeforeFirstSyncReturnsGatewayStarting(t *testing.T) {
	const (
		validKey   = "sk-agentcc-plugin-valid-001"
		unknownKey = "sk-agentcc-plugin-unknown-999"
	)
	ks := authpkg.NewKeyStore(config.AuthConfig{Enabled: true}, true)
	p := New(ks, true)

	// Before first sync: unknown key gets 503 gateway_starting with RetryAfterSec.
	t.Run("before sync unknown key gets 503", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.Metadata["authorization"] = "Bearer " + validKey

		res := p.ProcessRequest(context.Background(), rc)
		if res.Action != pipeline.ShortCircuit || res.Error == nil {
			t.Fatalf("action=%d err=%v, want ShortCircuit with 503", res.Action, res.Error)
		}
		if res.Error.Status != http.StatusServiceUnavailable || res.Error.Code != "gateway_starting" || res.Error.RetryAfterSec <= 0 {
			t.Fatalf("error = %+v, want 503 gateway_starting with positive RetryAfterSec", res.Error)
		}
	})

	// Before first sync: missing key still gets 401 invalid_api_key.
	t.Run("before sync missing key gets 401", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()

		res := p.ProcessRequest(context.Background(), rc)
		if res.Error == nil || res.Error.Status != http.StatusUnauthorized || res.Error.Code != "invalid_api_key" {
			t.Fatalf("error = %+v, want 401 invalid_api_key", res.Error)
		}
	})

	// Apply first sync with validKey.
	ks.SyncFromHashes([]authpkg.SyncedKey{{
		ID:       "key_plugin_1",
		Name:     "synced",
		Owner:    "owner-1",
		KeyHash:  authpkg.HashKey(validKey),
		Metadata: map[string]string{"org_id": "org-1", "user_id": "01234567-89ab-4cde-8fab-0123456789ab"},
	}})

	t.Run("after sync valid key passes", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.Metadata["authorization"] = "Bearer " + validKey

		res := p.ProcessRequest(context.Background(), rc)
		if res.Action != pipeline.Continue || res.Error != nil {
			t.Fatalf("action=%d err=%v, want Continue with nil error", res.Action, res.Error)
		}
	})

	t.Run("after sync unknown key gets 401", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.Metadata["authorization"] = "Bearer " + unknownKey

		res := p.ProcessRequest(context.Background(), rc)
		if res.Error == nil || res.Error.Status != http.StatusUnauthorized || res.Error.Code != "invalid_api_key" {
			t.Fatalf("error = %+v, want 401 invalid_api_key", res.Error)
		}
	})
}

func TestPluginStandaloneUnknownKeyReturnsUnauthorized(t *testing.T) {
	ks := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
	p := New(ks, true)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata["authorization"] = "Bearer sk-agentcc-standalone-unknown"

	res := p.ProcessRequest(context.Background(), rc)
	if res.Error == nil || res.Error.Status != http.StatusUnauthorized || res.Error.Code != "invalid_api_key" {
		t.Fatalf("error = %+v, want 401 invalid_api_key", res.Error)
	}
}
