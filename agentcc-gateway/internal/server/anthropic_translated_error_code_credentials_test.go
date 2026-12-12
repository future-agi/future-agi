package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// A translated /v1/messages request whose provider fails with an error the
// gateway does not attribute to that provider is answered through the
// Anthropic translator's error writer. A credential in a URL in that error's
// code never reaches the client's error body; a code with no credential in
// it reaches the client unchanged.

// translatedCodeSecret is the distinctive part of the synthetic credentials
// below.
const translatedCodeSecret = "codeSecretE2E5mK8"

// codeErrorProvider fails every call with its error.
type codeErrorProvider struct{ err *models.APIError }

func (p *codeErrorProvider) ID() string { return "code-error" }

func (p *codeErrorProvider) ChatCompletion(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	e := *p.err
	return nil, &e
}

func (p *codeErrorProvider) StreamChatCompletion(context.Context, *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	chunks := make(chan models.StreamChunk)
	errs := make(chan error, 1)
	e := *p.err
	errs <- &e
	close(chunks)
	close(errs)
	return chunks, errs
}

func (p *codeErrorProvider) ListModels(context.Context) ([]models.ModelObject, error) {
	return []models.ModelObject{{ID: "code-error-model", Object: "model", OwnedBy: "code-error"}}, nil
}

func (p *codeErrorProvider) Close() error { return nil }

func translatedErrorServer(t *testing.T, apiErr *models.APIError) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	registry.RegisterProvider("code-error", &codeErrorProvider{err: apiErr}, []string{"code-error-model"})
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv
}

// leaksTranslatedCodeSecret reports whether body holds the secret raw,
// JSON-escaped or percent-encoded.
func leaksTranslatedCodeSecret(body string) bool {
	escaped, _ := json.Marshal(translatedCodeSecret)
	for _, f := range []string{
		translatedCodeSecret,
		strings.Trim(string(escaped), `"`),
		url.QueryEscape(translatedCodeSecret),
		url.PathEscape(translatedCodeSecret),
	} {
		if strings.Contains(body, f) {
			return true
		}
	}
	return false
}

func TestTranslatedMessagesErrorBodyCarriesNoCredentialFromTheCode(t *testing.T) {
	key := "sk-test-" + translatedCodeSecret
	credentialCodes := map[string]string{
		"userinfo-password": "https://user:" + key + "@example.invalid/v1/chat",
		"query-api-key":     "https://example.invalid/v1/chat?api_key=" + key,
	}
	type tc struct {
		id       string
		apiErr   *models.APIError
		wantCode string // when set, the exact code the client must get
	}
	var cases []tc
	for shape, code := range credentialCodes {
		cases = append(cases,
			tc{id: "credential-url-in-code/" + shape, apiErr: &models.APIError{
				Status: http.StatusBadGateway, Type: models.ErrTypeServer, Code: code, Message: "upstream failed",
			}},
			// The message already holds the redactor's placeholder; the code
			// still holds a credential of its own.
			tc{id: "redacted-message-plus-credential-code/" + shape, apiErr: &models.APIError{
				Status: http.StatusBadGateway, Type: models.ErrTypeServer, Code: code,
				Message: "upstream failed at https://user:REDACTED@example.invalid/v1/chat",
			}},
		)
	}
	cases = append(cases, tc{id: "plain-code-provider_502", apiErr: &models.APIError{
		Status: http.StatusBadGateway, Type: models.ErrTypeServer, Code: "provider_502", Message: "upstream failed",
	}, wantCode: "provider_502"})

	for _, c := range cases {
		t.Run(c.id, func(t *testing.T) {
			srv := translatedErrorServer(t, c.apiErr)
			body := `{"model":"code-error-model","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/messages", bytes.NewBufferString(body))
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("anthropic-version", "2023-06-01")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			if w.Code != http.StatusBadGateway {
				t.Fatalf("%s: status %d, want 502", c.id, w.Code)
			}
			raw := w.Body.String()
			var got struct {
				Type  string `json:"type"`
				Error struct {
					Type    string `json:"type"`
					Message string `json:"message"`
					Code    string `json:"code"`
				} `json:"error"`
			}
			if err := json.Unmarshal([]byte(raw), &got); err != nil || got.Type != "error" {
				t.Fatalf("%s: not an Anthropic error body", c.id)
			}
			if leaksTranslatedCodeSecret(raw) || leaksTranslatedCodeSecret(got.Error.Code) || leaksTranslatedCodeSecret(got.Error.Message) {
				t.Errorf("%s: LEAK", c.id)
			} else {
				t.Logf("%s: OK", c.id)
			}
			if c.wantCode != "" && got.Error.Code != c.wantCode {
				t.Errorf("%s: code changed", c.id)
			}
			if c.wantCode == "" && !strings.Contains(got.Error.Code, "example.invalid") {
				t.Errorf("%s: the code lost more than its credential", c.id)
			}
		})
	}
}
