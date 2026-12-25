package azure

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Every stream asks for its usage, but not on an api-version that does not know the
// field: such a stream worked without it.
func TestAStreamAsksForItsUsageWhereAzureKnowsTheField(t *testing.T) {
	for version, want := range map[string]bool{"2024-06-01": false, "2024-08-01-preview": false, "2024-09-01-preview": true, "2024-10-21": true, "preview": true, "": true} {
		var asked bool
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var body map[string]json.RawMessage
			_ = json.NewDecoder(r.Body).Decode(&body)
			_, asked = body["stream_options"]
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, "data: [DONE]\n\n")
		}))
		cfg := config.ProviderConfig{BaseURL: server.URL, APIKey: "test-key", APIFormat: "azure"}
		if version != "" {
			cfg.Headers = map[string]string{"api-version": version}
		}
		p, err := New("azure", cfg)
		if err != nil {
			t.Fatal(err)
		}
		chunks, errs := p.StreamChatCompletion(t.Context(), &models.ChatCompletionRequest{Model: "gpt-4o", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}})
		for range chunks {
		}
		if err := <-errs; err != nil || asked != want {
			t.Errorf("api-version %q: asked %t, want %t, %v", version, asked, want, err)
		}
		server.Close()
	}
}
