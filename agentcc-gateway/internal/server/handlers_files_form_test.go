package server

import (
	"bytes"
	"encoding/json"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestUploadFileMalformedMultipartReturnsGenericInvalidFormMessage(t *testing.T) {
	cases := []struct {
		name        string
		contentType string
		body        string
		forbidden   []string
	}{
		{
			name:        "truncated_multipart_body",
			contentType: "multipart/form-data; boundary=broken-boundary",
			body:        "--broken-boundary\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.txt\"\r\n\r\npartial",
			forbidden:   []string{"EOF", "multipart:", "NextPart", "broken-boundary"},
		},
		{
			name:        "non_multipart_content_type",
			contentType: "application/json",
			body:        `{"purpose":"assistants"}`,
			forbidden:   []string{"Content-Type", "multipart/form-data", "isn't"},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var logBuf bytes.Buffer
			prevLogger := slog.Default()
			slog.SetDefault(slog.New(slog.NewTextHandler(&logBuf, nil)))
			defer slog.SetDefault(prevLogger)

			s := asyncNetworkTestServer(t, config.IPACLConfig{}, nil, nil, false)
			gate := middleware.KeyAuth(s.keyStore, true, nil)

			req := httptest.NewRequest(http.MethodPost, "/v1/files", strings.NewReader(tc.body))
			req.Header.Set("Authorization", "Bearer "+asyncNetworkKey)
			req.Header.Set("Content-Type", tc.contentType)
			w := httptest.NewRecorder()
			gate(http.HandlerFunc(s.handlers.UploadFile)).ServeHTTP(w, req)

			if w.Code != http.StatusBadRequest {
				t.Fatalf("status = %d, want %d; body=%s", w.Code, http.StatusBadRequest, w.Body.String())
			}

			var errResp models.ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &errResp); err != nil {
				t.Fatalf("decode error response: %v (raw=%q)", err, w.Body.String())
			}
			if errResp.Error.Code != "invalid_form" {
				t.Errorf("error code = %q, want %q", errResp.Error.Code, "invalid_form")
			}
			if errResp.Error.Message != "Invalid multipart form data" {
				t.Errorf("error message = %q, want %q", errResp.Error.Message, "Invalid multipart form data")
			}
			rawBody := w.Body.String()
			for _, snippet := range tc.forbidden {
				if strings.Contains(rawBody, snippet) {
					t.Errorf("response body %q unexpectedly contains parser detail %q", rawBody, snippet)
				}
			}
			if !strings.Contains(logBuf.String(), "failed to parse multipart upload form") {
				t.Errorf("server log %q did not record multipart parse failure", logBuf.String())
			}
		})
	}
}
