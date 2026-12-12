package logging

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

func TestLoggingSinksRedactProviderURLKeyAndBearerToken(t *testing.T) {
	const (
		host   = "api.provider.invalid"
		urlKey = "SYNTHURLKEY917LOG"
		bearer = "SYNTHBEARER917LOG"
		text   = "upstream rejected https://" + host + "/v1/chat?alt=sse&key=" + urlKey + " with Authorization: Bearer " + bearer
	)

	jsonBody, err := json.Marshal(map[string]any{
		"error": map[string]any{
			"message": text,
			"type":    text,
			"code":    text,
		},
	})
	if err != nil {
		t.Fatal(err)
	}

	cases := []struct {
		name   string
		status int
		body   string
	}{
		{"json_error", http.StatusBadRequest, string(jsonBody)},
		{"raw_fallback", http.StatusBadGateway, "<html>" + text + "</html>"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				w.WriteHeader(tc.status)
				_, _ = io.WriteString(w, tc.body)
			}))
			defer up.Close()

			p, err := openai.New("openai-log-test", config.ProviderConfig{
				BaseURL:   up.URL,
				APIKey:    "test-key",
				APIFormat: "openai",
			})
			if err != nil {
				t.Fatalf("openai.New: %v", err)
			}
			defer func() { _ = p.Close() }()

			_, callErr := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model:    "gpt-4o",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			})
			var apiErr *models.APIError
			if !errors.As(callErr, &apiErr) {
				t.Fatalf("ChatCompletion error = %T (%v), want *models.APIError", callErr, callErr)
			}

			rc := erroredRequest(tc.name, apiErr)
			defer rc.Release()

			s, ok := sinksFor(t, tc.name, rc)
			if !ok {
				return
			}

			for sink, out := range map[string][]byte{
				"request_log":        s.requestRaw,
				"trace_record":       s.traceRaw,
				"request_trace_line": s.slogRaw,
			} {
				raw := string(out)
				for _, secret := range []string{urlKey, bearer} {
					if holdsSecret(out, secret) {
						t.Errorf("%s leaked %q: %s", sink, secret, raw)
					}
				}
				if strings.Contains(raw, "REDACTEDREDACTED") {
					t.Errorf("%s contains repeated placeholder: %s", sink, raw)
				}
				if !strings.Contains(raw, host) {
					t.Errorf("%s lost diagnostic host %q: %s", sink, host, raw)
				}
			}
		})
	}
}
