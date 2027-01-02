package openai

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A text completion that has its finish_reason is whole, however its connection closes
// afterwards. One that breaks off before that is an error.
func TestTextCompletionStreamWhoseConnectionBreaks(t *testing.T) {
	const (
		text   = `{"choices":[{"index":0,"text":"hi"}]}`
		finish = `{"choices":[{"index":0,"text":"","finish_reason":"stop"}]}`
		second = `{"choices":[{"index":1,"text":"ho"}]}`
	)
	for name, tc := range map[string]struct {
		events []string
		failed bool
	}{
		"after the finish_reason":       {[]string{text, finish}, false},
		"after [DONE]":                  {[]string{text, finish, "[DONE]"}, false},
		"before the finish_reason":      {[]string{text}, true},
		"while another choice is going": {[]string{text, second, finish}, true},
	} {
		t.Run(name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				for _, event := range tc.events {
					fmt.Fprintf(w, "data: %s\n\n", event)
				}
				w.(http.Flusher).Flush()
				panic(http.ErrAbortHandler) // cuts the connection inside the body
			}))
			defer srv.Close()
			p, err := New("openai", config.ProviderConfig{BaseURL: srv.URL, APIKey: "sk-test", APIFormat: "openai"})
			if err != nil {
				t.Fatal(err)
			}
			chunks, errs := p.StreamTextCompletion(context.Background(), &models.CompletionRequest{Model: "m"})
			got := 0
			for range chunks {
				got++
			}
			if err := <-errs; (err != nil) != tc.failed {
				t.Errorf("error = %v, want one: %v", err, tc.failed)
			}
			if want := len(tc.events); got != want && !(name == "after [DONE]" && got == want-1) {
				t.Errorf("%d chunks, want %d", got, want)
			}
		})
	}
}
