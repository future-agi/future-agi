package accountpool

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"
)

func TestOAuthRefreshAnthropicLegacyRedirect307And308(t *testing.T) {
	for _, status := range []int{http.StatusTemporaryRedirect, http.StatusPermanentRedirect} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			var calls int
			var redirectedHost string
			client := &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
				calls++
				if calls == 1 {
					return &http.Response{
						StatusCode: status,
						Header:     http.Header{"Location": []string{"https://platform.claude.com/v1/oauth/token"}},
						Body:       io.NopCloser(strings.NewReader("")),
						Request:    req,
					}, nil
				}
				redirectedHost = req.Host
				return jsonResponse(http.StatusOK, map[string]string{"access_token": "new-access", "refresh_token": "new-refresh"}), nil
			})}
			m := NewOAuthManager(client)
			mat, err := m.ForceRefreshToken(context.Background(), "legacy", CredentialMaterial{
				RefreshToken: "old-refresh",
				TokenURL:     "https://console.anthropic.com/v1/oauth/token",
			}, nil)
			if err != nil {
				t.Fatalf("ForceRefreshToken: %v", err)
			}
			if calls != 2 || redirectedHost != "platform.claude.com" {
				t.Fatalf("redirect calls=%d host=%q, want 2 and platform.claude.com", calls, redirectedHost)
			}
			if mat.AccessToken != "new-access" || mat.RefreshToken != "new-refresh" {
				t.Fatalf("unexpected token material: %+v", mat)
			}
		})
	}
}

func TestOAuthRefreshInvalidGrantIncludesProviderError(t *testing.T) {
	m := NewOAuthManager(&http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		return jsonResponse(http.StatusBadRequest, map[string]string{
			"error":             "invalid_grant",
			"error_description": "refresh token expired",
		}), nil
	})})
	_, err := m.ForceRefreshToken(context.Background(), "expired", CredentialMaterial{
		RefreshToken: "old-refresh",
		TokenURL:     AnthropicOAuthTokenURL,
	}, nil)
	if err == nil || !strings.Contains(err.Error(), "invalid_grant") || !strings.Contains(err.Error(), "refresh token expired") {
		t.Fatalf("error=%v, want invalid_grant details", err)
	}
}
