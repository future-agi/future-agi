package middleware

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestAuthenticateRequestAPIKeyReportsStoreUnavailable(t *testing.T) {
	ks := auth.NewKeyStore(config.AuthConfig{
		Keys: []config.AuthKeyConfig{{Key: "sk-valid-key-store", Name: "valid"}},
	})
	down := true
	ks.SetRevocationChecker(func(context.Context, *auth.APIKey) (bool, error) {
		if down {
			return false, errors.New("redis circuit breaker open")
		}
		return false, nil
	})
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	req.Header.Set("Authorization", "Bearer sk-valid-key-store")

	key, _, err := AuthenticateRequestAPIKey(ks, req)
	if key != nil || !errors.Is(err, auth.ErrAuthStoreUnavailable) {
		t.Fatalf("store down: key=%v err=%v, want nil and ErrAuthStoreUnavailable", key, err)
	}

	down = false
	key, raw, err := AuthenticateRequestAPIKey(ks, req)
	if key == nil || raw != "sk-valid-key-store" || err != nil {
		t.Fatalf("store up: key=%v raw=%q err=%v", key, raw, err)
	}

	bad := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	bad.Header.Set("Authorization", "Bearer sk-unknown")
	if key, _, err := AuthenticateRequestAPIKey(ks, bad); key != nil || err != nil {
		t.Fatalf("unknown key: key=%v err=%v, want nil, nil (401)", key, err)
	}
}
