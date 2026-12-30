package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers/azure"
)

// A client in the Gemini format that asks for JSON, and does not say the word, gets an
// answer from Azure OpenAI, which refuses json_object without it.
func TestGeminiClientGetsJSONFromAzure(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		_, messages, _ := strings.Cut(string(raw), `"messages":`)
		messages, _, _ = strings.Cut(messages, `"response_format"`)
		w.Header().Set("Content-Type", "application/json")
		switch {
		case !strings.Contains(string(raw), `"type":"json_object"`) || !strings.Contains(messages, "JSON"):
			w.WriteHeader(http.StatusBadRequest)
			_, _ = io.WriteString(w, `{"error":{"message":"'messages' must contain the word 'json' in some form, to use 'response_format' of type 'json_object'.","type":"invalid_request_error"}}`)
		case strings.Contains(string(raw), `"stream":true`):
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, `data: {"id":"c","choices":[{"index":0,"delta":{"content":"[1]"},"finish_reason":"stop"}]}`+"\n\ndata: [DONE]\n\n")
		default:
			_, _ = io.WriteString(w, `{"id":"c","choices":[{"index":0,"message":{"role":"assistant","content":"[1]"},"finish_reason":"stop"}]}`)
		}
	}))
	defer upstream.Close()
	p, err := azure.New("azure", config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key"})
	if err != nil {
		t.Fatal(err)
	}
	srv, _ := newCachedResponsesBridgeServer(t)
	srv.registry.RegisterProvider(p.ID(), p, []string{"gpt-4o"})
	for _, action := range []string{"generateContent", "streamGenerateContent?alt=sse"} {
		w := askBridge(srv, "/v1beta/models/gpt-4o:"+action, `{"contents":[{"role":"user","parts":[{"text":"One number."}]}],"generationConfig":{"responseMimeType":"application/json"}}`)
		if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"text":"[1]"`) {
			t.Errorf("%s: status %d: %s", action, w.Code, w.Body)
		}
	}
}
