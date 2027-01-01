package openai

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestVercelSystemOneEndpointAndSuccess(t *testing.T) {
	for _, tc := range []struct {
		name   string
		suffix string
	}{
		{"bare_base_url", ""},
		{"v1_base_url", "/v1"},
		{"v1_trailing_slash", "/v1/"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var gotPath, gotAuth, gotBody string
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				gotPath = r.URL.Path
				gotAuth = r.Header.Get("Authorization")
				b, _ := io.ReadAll(r.Body)
				gotBody = string(b)
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(`{"model":"typesafe-ai/jev-1.14.0","answers":{"q1":{"type":"noul","noul":0.9}},"usage":{"input_tokens":500,"output_tokens":0}}`))
			}))
			defer srv.Close()

			p, err := New("vercel", config.ProviderConfig{
				Type:    "vercel",
				BaseURL: srv.URL + tc.suffix,
				APIKey:  "synthetic-vercel-key",
				Managed: true,
			})
			if err != nil {
				t.Fatalf("New: %v", err)
			}
			if !p.IsVercelAPI() {
				t.Fatal("IsVercelAPI() = false, want true")
			}

			raw := []byte(`{"model":"typesafe-ai/jev-1.14.0","state":{"ticket":"ok"},"questions":{"q1":{"type":"noul"}}}`)
			req, apiErr := models.ParseDecisionRequest(raw)
			if apiErr != nil {
				t.Fatalf("ParseDecisionRequest: %v", apiErr)
			}
			resp, err := p.VercelSystemOne(context.Background(), req)
			if err != nil {
				t.Fatalf("VercelSystemOne: %v", err)
			}
			if gotPath != "/typesafe/v1/systemone" {
				t.Errorf("path = %q, want /typesafe/v1/systemone", gotPath)
			}
			if gotAuth != "Bearer synthetic-vercel-key" {
				t.Errorf("Authorization = %q, want Bearer synthetic-vercel-key", gotAuth)
			}
			if gotBody != string(raw) {
				t.Errorf("body = %q, want %q", gotBody, string(raw))
			}
			if resp.Model != "typesafe-ai/jev-1.14.0" || resp.Usage.InputTokens != 500 {
				t.Errorf("resp = %+v", resp)
			}
		})
	}
}

func TestVercelSystemOneManagedBillingErrorsFailClosed(t *testing.T) {
	for _, status := range []int{http.StatusUnauthorized, http.StatusPaymentRequired, http.StatusForbidden} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Retry-After", "45")
				w.WriteHeader(status)
				_, _ = w.Write([]byte(`{"error":{"message":"synthetic-vercel-key team billing failed"}}`))
			}))
			defer srv.Close()

			p, err := New("vercel", config.ProviderConfig{
				Type:    "vercel",
				BaseURL: srv.URL,
				APIKey:  "synthetic-vercel-key",
				Managed: true,
			})
			if err != nil {
				t.Fatalf("New: %v", err)
			}
			req, _ := models.ParseDecisionRequest([]byte(`{"model":"typesafe-ai/jev","state":{"ticket":"order-42"},"questions":{"q1":{"type":"noul"}}}`))
			_, err = p.VercelSystemOne(context.Background(), req)
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("err = %v, want *models.APIError", err)
			}
			if apiErr.Status != http.StatusServiceUnavailable || apiErr.Code != "managed_billing_unavailable" {
				t.Errorf("got status=%d code=%q, want 503 managed_billing_unavailable", apiErr.Status, apiErr.Code)
			}
			if !apiErr.ProviderRejected {
				t.Error("ProviderRejected = false, want true so hold is voided")
			}
			if apiErr.UpstreamStatus != status {
				t.Errorf("UpstreamStatus = %d, want %d", apiErr.UpstreamStatus, status)
			}
			if strings.Contains(apiErr.Message, "synthetic-vercel-key") {
				t.Errorf("message leaks key: %q", apiErr.Message)
			}
			if strings.Contains(strings.ToLower(apiErr.Message), "vercel") {
				t.Errorf("message leaks vendor name: %q", apiErr.Message)
			}
		})
	}
}

func TestVercelSystemOneDoesNotFollowRedirects(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Location", "https://elsewhere.example/typesafe/v1/systemone")
		w.WriteHeader(http.StatusFound)
	}))
	defer srv.Close()

	p, err := New("vercel", config.ProviderConfig{
		Type:    "vercel",
		BaseURL: srv.URL,
		APIKey:  "synthetic-vercel-key",
		Managed: true,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	req, _ := models.ParseDecisionRequest([]byte(`{"model":"typesafe-ai/jev","state":"s","questions":{"q1":{"type":"noul"}}}`))
	_, err = p.VercelSystemOne(context.Background(), req)
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr.Status != http.StatusBadGateway || !apiErr.ProviderRejected {
		t.Fatalf("redirect err = %+v, want 502 with ProviderRejected=true", apiErr)
	}
	if strings.Contains(strings.ToLower(apiErr.Message), "vercel") || !strings.Contains(apiErr.Message, "Decision model") {
		t.Errorf("redirect message = %q, want white-labeled Decision model error", apiErr.Message)
	}
}

func TestVercelSystemOneWhiteLabelsErrors(t *testing.T) {
	for _, tc := range []struct {
		name       string
		status     int
		body       string
		cancelCtx  bool
		wantStatus int
		wantSubstr string
	}{
		{
			name:       "timeout_context",
			cancelCtx:  true,
			wantStatus: http.StatusGatewayTimeout,
			wantSubstr: "Decision model",
		},
		{
			name:       "upstream_500",
			status:     http.StatusInternalServerError,
			body:       `{"error":{"message":"Vercel gateway failure"}}`,
			wantStatus: http.StatusBadGateway,
			wantSubstr: "Decision model",
		},
		{
			name:       "upstream_400_mentioning_vercel_falls_back",
			status:     http.StatusBadRequest,
			body:       `{"error":{"message":"Vercel AI Gateway rejected parameter"}}`,
			wantStatus: http.StatusBadRequest,
			wantSubstr: "Decision model rejected the request.",
		},
		{
			name:       "upstream_400_generic_message_preserved",
			status:     http.StatusBadRequest,
			body:       `{"error":{"message":"unknown question type"}}`,
			wantStatus: http.StatusBadRequest,
			wantSubstr: "unknown question type",
		},
		{
			name:       "invalid_json_200",
			status:     http.StatusOK,
			body:       `not-json`,
			wantStatus: http.StatusBadGateway,
			wantSubstr: "Decision model",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if tc.status != 0 {
					w.WriteHeader(tc.status)
					_, _ = w.Write([]byte(tc.body))
				}
			}))
			defer srv.Close()

			p, err := New("vercel", config.ProviderConfig{
				Type:    "vercel",
				BaseURL: srv.URL,
				APIKey:  "synthetic-vercel-key",
				Managed: true,
			})
			if err != nil {
				t.Fatalf("New: %v", err)
			}
			req, _ := models.ParseDecisionRequest([]byte(`{"model":"typesafe-ai/jev","state":{"ticket":"order-42"},"questions":{"q1":{"type":"noul"}}}`))
			ctx := context.Background()
			if tc.cancelCtx {
				var cancel context.CancelFunc
				ctx, cancel = context.WithDeadline(ctx, time.Now().Add(-time.Second))
				defer cancel()
			}
			_, err = p.VercelSystemOne(ctx, req)
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("err = %v, want *models.APIError", err)
			}
			if apiErr.Status != tc.wantStatus {
				t.Errorf("status = %d, want %d (msg=%q)", apiErr.Status, tc.wantStatus, apiErr.Message)
			}
			if strings.Contains(strings.ToLower(apiErr.Message), "vercel") {
				t.Errorf("message leaks vercel: %q", apiErr.Message)
			}
			if !strings.Contains(apiErr.Message, tc.wantSubstr) {
				t.Errorf("message = %q, want substring %q", apiErr.Message, tc.wantSubstr)
			}
		})
	}
}
