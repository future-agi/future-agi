package models

import (
	"bytes"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestNativeRelayStatusError(t *testing.T) {
	for _, tc := range []struct{ status, want int }{
		{199, http.StatusBadGateway},
		{200, 0},
		{299, 0},
		{300, http.StatusBadGateway},
		{399, http.StatusBadGateway},
		{400, http.StatusBadRequest},
		{503, http.StatusServiceUnavailable},
	} {
		err := NativeRelayStatusError(tc.status)
		if tc.want == 0 {
			if err != nil {
				t.Errorf("status %d: want success, got %v", tc.status, err)
			}
		} else if err == nil || err.Status != tc.want || err.UpstreamStatus != tc.status {
			t.Errorf("status %d: want HTTP %d with original provider status, got %+v", tc.status, tc.want, err)
		}
	}
}

func TestWriteError(t *testing.T) {
	tests := []struct {
		name       string
		err        *APIError
		wantStatus int
		wantType   string
		wantCode   string
	}{
		{
			name:       "bad request",
			err:        ErrBadRequest("invalid_model", "model not found"),
			wantStatus: 400,
			wantType:   ErrTypeInvalidRequest,
			wantCode:   "invalid_model",
		},
		{
			name:       "unauthorized",
			err:        ErrUnauthorized("invalid API key"),
			wantStatus: 401,
			wantType:   ErrTypeAuthentication,
			wantCode:   "invalid_api_key",
		},
		{
			name:       "rate limit",
			err:        ErrTooManyRequests("rate limit exceeded"),
			wantStatus: 429,
			wantType:   ErrTypeRateLimit,
			wantCode:   "rate_limit_exceeded",
		},
		{
			name:       "internal",
			err:        ErrInternal("something broke"),
			wantStatus: 500,
			wantType:   ErrTypeServer,
			wantCode:   "internal_error",
		},
		{
			name:       "upstream",
			err:        ErrUpstreamProvider(500, "provider error"),
			wantStatus: 502,
			wantType:   ErrTypeUpstream,
			wantCode:   "provider_500",
		},
		{
			name:       "gateway timeout",
			err:        ErrGatewayTimeout("timed out"),
			wantStatus: 504,
			wantType:   ErrTypeGatewayTimeout,
			wantCode:   "gateway_timeout",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			w := httptest.NewRecorder()
			WriteError(w, tt.err)

			if w.Code != tt.wantStatus {
				t.Errorf("status = %d, want %d", w.Code, tt.wantStatus)
			}

			var resp ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
				t.Fatalf("failed to parse response: %v", err)
			}

			if resp.Error.Type != tt.wantType {
				t.Errorf("type = %q, want %q", resp.Error.Type, tt.wantType)
			}
			if resp.Error.Code != tt.wantCode {
				t.Errorf("code = %q, want %q", resp.Error.Code, tt.wantCode)
			}

			if ct := w.Header().Get("Content-Type"); ct != "application/json" {
				t.Errorf("content-type = %q, want application/json", ct)
			}
		})
	}
}

func TestAPIErrorImplementsError(t *testing.T) {
	err := ErrBadRequest("test", "test message")
	var e error = err
	if e.Error() == "" {
		t.Error("Error() should return non-empty string")
	}
}

func TestWriteErrorFromError(t *testing.T) {
	t.Run("api error", func(t *testing.T) {
		w := httptest.NewRecorder()
		WriteErrorFromError(w, ErrBadRequest("test", "test"))
		if w.Code != http.StatusBadRequest {
			t.Errorf("status = %d, want %d", w.Code, http.StatusBadRequest)
		}
	})

	t.Run("generic error", func(t *testing.T) {
		w := httptest.NewRecorder()
		var value any
		WriteErrorFromError(w, json.Unmarshal([]byte("invalid"), &value))
		if w.Code != http.StatusInternalServerError {
			t.Errorf("status = %d, want %d", w.Code, http.StatusInternalServerError)
		}
	})
}

// The error WriteErrorFromError hides from the caller is logged without a
// key-shaped token or a URL credential in it, and keeps the rest of its text.
// An APIError built without a constructor reaches the caller without a
// configured credential.
func TestWriteErrorFromErrorOmitsCredentials(t *testing.T) {
	t.Run("logged generic error", func(t *testing.T) {
		shapedKey := "sk-proj-" + strings.Repeat("Qx7", 12)
		queryKey := "write-error-query-key-" + strings.Repeat("2", 12)
		var logs bytes.Buffer
		prev := slog.Default()
		slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
		t.Cleanup(func() { slog.SetDefault(prev) })

		w := httptest.NewRecorder()
		WriteErrorFromError(w, errors.New("dial failed for "+shapedKey+" at https://upstream.example.test/v1?key="+queryKey))

		out := logs.String()
		if !strings.Contains(out, "internal error sanitized for client") || !strings.Contains(out, "dial failed for") {
			t.Fatalf("the hidden error was not logged with its text: %s", strings.NewReplacer(shapedKey, "<key>", queryKey, "<query-key>").Replace(out))
		}
		if strings.Contains(out, shapedKey) {
			t.Error("the logged error kept the key-shaped token")
		}
		if strings.Contains(out, queryKey) {
			t.Error("the logged error kept the URL query key")
		}
	})

	t.Run("api error built directly", func(t *testing.T) {
		configKey := "write-error-config-credential-" + strings.Repeat("3", 16)
		AddConfigSecrets(configKey)
		w := httptest.NewRecorder()
		WriteErrorFromError(w, &APIError{Status: http.StatusUnauthorized, Type: ErrTypeAuthentication, Code: "provider_401", Message: "upstream rejected credential " + configKey})

		var resp ErrorResponse
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
			t.Fatalf("failed to parse response: %v", err)
		}
		if strings.Contains(resp.Error.Message, configKey) {
			t.Error("the response kept the configured credential")
		}
		if !strings.Contains(resp.Error.Message, "upstream rejected credential") {
			t.Errorf("the response lost the message: %q", strings.ReplaceAll(resp.Error.Message, configKey, "<config>"))
		}
	})
}
