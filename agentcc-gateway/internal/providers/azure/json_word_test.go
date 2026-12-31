package azure

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Azure OpenAI refuses json_object when no message has the word "json", which a Gemini
// client cannot know. A chat client's own request goes out as it came.
func TestJSONWordGoesToAzure(t *testing.T) {
	const refusal = `{"error":{"message":"'messages' must contain the word 'json' in some form, to use 'response_format' of type 'json_object'.","type":"invalid_request_error","param":"messages","code":null}}`
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var sent struct {
			Stream   bool            `json:"stream"`
			Messages json.RawMessage `json:"messages"`
		}
		raw, _ := io.ReadAll(r.Body)
		_ = json.Unmarshal(raw, &sent)
		switch {
		case !strings.Contains(strings.ToLower(string(sent.Messages)), "json"):
			w.WriteHeader(http.StatusBadRequest)
			_, _ = io.WriteString(w, refusal)
		case sent.Stream:
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, `data: {"id":"c","choices":[{"index":0,"delta":{"content":"{}"},"finish_reason":"stop"}]}`+"\n\ndata: [DONE]\n\n")
		default:
			_, _ = io.WriteString(w, `{"id":"c","choices":[{"index":0,"message":{"role":"assistant","content":"{}"},"finish_reason":"stop"}]}`)
		}
	}))
	defer upstream.Close()
	p := newTestProvider(t, upstream.URL)
	defer p.Close()
	for from, answered := range map[string]bool{"google": true, "": false} {
		req := &models.ChatCompletionRequest{Model: "gpt-4o", TranslatedFrom: from, ResponseFormat: &models.ResponseFormat{Type: "json_object"},
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"Two colors."`)}}}
		if _, err := p.ChatCompletion(context.Background(), req); (err == nil) != answered {
			t.Errorf("from %q: err = %v, want an answer = %v", from, err, answered)
		}
		chunks, errs := p.StreamChatCompletion(context.Background(), req)
		for range chunks {
		}
		if err := <-errs; (err == nil) != answered {
			t.Errorf("from %q, streamed: err = %v, want an answer = %v", from, err, answered)
		}
	}
}
