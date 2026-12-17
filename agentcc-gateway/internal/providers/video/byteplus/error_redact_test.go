package byteplus

import (
	"context"
	"encoding/json"
	"net/http"
	"strings"
	"testing"

	video "github.com/futureagi/agentcc-gateway/internal/providers/video"
)

func TestBytePlusPollErrorRedactsCredentialsAndKeepsCode(t *testing.T) {
	const (
		host   = "api.provider.invalid"
		urlKey = "SYNTHURLKEY917BP"
		bearer = "SYNTHBEARER917BP"
		skKey  = "sk-proj-SYNTHBP9170001"
		msg    = "failed calling https://" + host + "/api/v3/tasks?alt=json&key=" + urlKey + " with Authorization: Bearer " + bearer + " and " + skKey
	)

	payload, err := json.Marshal(map[string]any{
		"id":     "cgt-redact-917",
		"status": "failed",
		"error": map[string]any{
			"code":    "insufficient_quota",
			"message": msg,
		},
	})
	if err != nil {
		t.Fatal(err)
	}

	a := testAdapter(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write(payload)
	})

	obs, err := a.Poll(context.Background(), video.ProviderRef{ProviderJobID: "cgt-redact-917"})
	if err != nil {
		t.Fatalf("Poll error: %v", err)
	}
	if obs.Error == nil {
		t.Fatal("expected observation error")
	}
	if obs.Error.Code != "insufficient_quota" {
		t.Errorf("Code = %q, want insufficient_quota", obs.Error.Code)
	}
	for _, secret := range []string{urlKey, bearer, skKey} {
		if strings.Contains(obs.Error.Message, secret) {
			t.Errorf("Message leaked %q: %q", secret, obs.Error.Message)
		}
	}
	if !strings.Contains(obs.Error.Message, host+"/api/v3/tasks") {
		t.Errorf("Message lost diagnostic URL context: %q", obs.Error.Message)
	}
	if strings.Contains(obs.Error.Message, "REDACTEDREDACTED") {
		t.Errorf("Message contains repeated placeholder: %q", obs.Error.Message)
	}
}

func TestBytePlusUpstreamAndPollErrorsRedactOwnAPIKey(t *testing.T) {
	const ownKey = "bp-own-credential-918273645"

	t.Run("poll error message", func(t *testing.T) {
		payload, err := json.Marshal(map[string]any{
			"id":     "cgt-ownkey-1",
			"status": "failed",
			"error": map[string]any{
				"code":    "auth_failed",
				"message": "rejected credential " + ownKey + " at upstream",
			},
		})
		if err != nil {
			t.Fatal(err)
		}
		a := testAdapter(t, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write(payload)
		})
		a.cfg.Provider.APIKey = ownKey

		obs, err := a.Poll(context.Background(), video.ProviderRef{ProviderJobID: "cgt-ownkey-1"})
		if err != nil {
			t.Fatalf("Poll error: %v", err)
		}
		if obs.Error == nil {
			t.Fatal("expected observation error")
		}
		if strings.Contains(obs.Error.Message, ownKey) {
			t.Errorf("poll error leaked own API key: %q", obs.Error.Message)
		}
	})

	t.Run("upstream HTTP error body", func(t *testing.T) {
		a := testAdapter(t, func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(http.StatusInternalServerError)
			_, _ = w.Write([]byte(`{"error":"upstream failed for ` + ownKey + `"}`))
		})
		a.cfg.Provider.APIKey = ownKey

		_, err := a.Poll(context.Background(), video.ProviderRef{ProviderJobID: "cgt-ownkey-2"})
		if err == nil {
			t.Fatal("expected upstream error")
		}
		upErr, ok := err.(*video.UpstreamError)
		if !ok {
			t.Fatalf("expected *video.UpstreamError, got %T: %v", err, err)
		}
		if upErr.Code != "provider_unavailable" {
			t.Fatalf("Code = %q, want provider_unavailable", upErr.Code)
		}
		if strings.Contains(string(upErr.Body), ownKey) {
			t.Errorf("UpstreamError.Body leaked own API key: %q", string(upErr.Body))
		}
	})
}
