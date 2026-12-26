package anthropic

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A refusal of a native call is one error, streamed or not: the provider's status, the
// code made from it where the provider names none, and how long it asks to wait.
func TestNativeErrorIsOneFormForBothKindsOfCall(t *testing.T) {
	for _, tt := range []struct {
		name, body, code string
		status, as       int
		made             bool // the code is ours, not the provider's
	}{
		{"overloaded", `{"type":"error","error":{"type":"overloaded_error","message":"synthetic overload"}}`, "provider_529", 529, http.StatusBadGateway, true},
		{"a code of its own", `{"error":{"message":"synthetic","code":"bad_shape"}}`, "bad_shape", http.StatusUnprocessableEntity, http.StatusUnprocessableEntity, false},
	} {
		t.Run(tt.name, func(t *testing.T) {
			ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Retry-After", "7")
				w.WriteHeader(tt.status)
				_, _ = w.Write([]byte(tt.body))
			}))
			defer ts.Close()
			p := newTestProvider(t, ts.URL)
			body, status, headers, err := p.CreateAnthropicMessage(context.Background(), []byte(`{}`), nil)
			if err != nil {
				t.Fatal(err)
			}
			_, _, streamErr := p.StreamAnthropicMessage(context.Background(), []byte(`{}`), nil)
			var streamed *models.APIError
			if !errors.As(streamErr, &streamed) {
				t.Fatalf("the refused stream gave %v", streamErr)
			}
			for form, e := range map[string]*models.APIError{"whole": NativeError(status, headers, body), "streamed": streamed} {
				if e.Status != tt.as || e.ProviderStatus != tt.status || e.UpstreamStatus != tt.status || e.Code != tt.code || e.SynthesizedCode != tt.made || e.RetryAfter != "7" {
					t.Errorf("%s: %+v", form, e)
				}
			}
		})
	}
}
