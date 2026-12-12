package providers

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

func TestStreamParseWarningsOmitProviderText(t *testing.T) {
	// The decoder quotes this number in its error; the frame also carries
	// unrelated text that must not appear as a separate log attribute.
	const number = "1e76543"
	for _, tc := range []struct {
		route, format, badField, nextEvent string
		warns                              bool
	}{
		{"anthropic", "anthropic", `"index":` + number, `{"type":"message_start","message":{}}`, false},
		{"cohere", "cohere", `"type":false`, `{"type":"message-end"}`, false},
		{"gemini", "gemini", `"usageMetadata":{"promptTokenCount":` + number + `}`, `{"candidates":[{"finishReason":"STOP"}]}`, true},
		{"azure", "azure", `"created":` + number, `{"id":"ok"}`, true},
		{"openai", "openai", `"created":` + number, `{"id":"ok"}`, true},
		{"responses", "openai", `"response":{"created_at":` + number + `}`, `{"type":"response.completed"}`, true},
	} {
		t.Run(tc.route, func(t *testing.T) {
			logs := captureProviderLogs(t)
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprintf(w, "data: {%s,\"detail\":\"sample-frame-text\"}\n\ndata: %s\n\n", tc.badField, tc.nextEvent)
				// OpenAI-format chat streams always end with [DONE]; one that
				// closes without it is reported as an incomplete stream.
				if tc.route == "azure" || tc.route == "openai" {
					fmt.Fprint(w, "data: [DONE]\n\n")
				}
			}))
			defer srv.Close()
			p, err := createProvider("test-provider", configFor(tc.format, srv.URL))
			if err != nil {
				t.Fatal(err)
			}
			defer p.Close()
			stream := p.StreamChatCompletion
			if tc.route == "responses" {
				stream = p.(*openai.Provider).StreamChatCompletionViaResponses
			}
			chunks, errs := stream(t.Context(), &models.ChatCompletionRequest{
				Model:    "test-model",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
			})
			count := 0
			for range chunks {
				count++
			}
			for err := range errs {
				t.Fatal(err)
			}
			if count == 0 {
				t.Fatal("valid event after the malformed frame was not forwarded")
			}
			out := logs.String()
			if strings.Contains(out, number) || strings.Contains(out, "sample-frame-text") || strings.Contains(out, "cannot unmarshal") {
				t.Error("provider frame or decoder message appeared in logs")
			}
			// Some parsers skip malformed frames without emitting a warning.
			if tc.warns && (!strings.Contains(out, "error_type=*json.UnmarshalTypeError") || !strings.Contains(out, "provider=test-provider")) {
				t.Error("parse warning did not identify the error type and provider")
			}
		})
	}
}

func TestCitationParseWarningOmitsProviderText(t *testing.T) {
	logs := captureProviderLogs(t)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		io.WriteString(w, `{"content":[{"type":"text","text":"answer","citations":"sample-citation-text"}]}`)
	}))
	defer srv.Close()
	p, err := createProvider("test-provider", configFor("anthropic", srv.URL))
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()
	_, err = p.ChatCompletion(t.Context(), &models.ChatCompletionRequest{
		Model:    "test-model",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	})
	if err != nil {
		t.Fatal(err)
	}
	out := logs.String()
	if !strings.Contains(out, "error_type=*json.UnmarshalTypeError") || strings.Contains(out, "cannot unmarshal") || strings.Contains(out, "sample-citation-text") {
		t.Error("citation warning must identify the error type without the decoder message or payload")
	}
}
