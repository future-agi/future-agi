package openrouter

import (
	"context"
	"net/http"
	"strings"
	"testing"

	video "github.com/futureagi/agentcc-gateway/internal/providers/video"
)

func TestOpenRouterUpstreamErrorRedactsOwnAPIKey(t *testing.T) {
	const ownKey = "or-own-credential-918273645"
	a := testAdapter(t, func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = w.Write([]byte(`{"error":{"message":"failed for key ` + ownKey + `"}}`))
	})
	a.cfg.Provider.APIKey = ownKey

	_, err := a.Poll(context.Background(), video.ProviderRef{ProviderJobID: "gen-ownkey-1"})
	if err == nil {
		t.Fatal("expected upstream error")
	}
	upErr, ok := err.(*video.UpstreamError)
	if !ok {
		t.Fatalf("expected *video.UpstreamError, got %T: %v", err, err)
	}
	if strings.Contains(string(upErr.Body), ownKey) {
		t.Errorf("UpstreamError.Body leaked own API key: %q", string(upErr.Body))
	}
}
