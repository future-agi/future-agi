package openai

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestOpenRouterBodyFieldsAbsentOnVercelHost(t *testing.T) {
	var rawBody map[string]json.RawMessage
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer r.Body.Close()
		if err := json.NewDecoder(r.Body).Decode(&rawBody); err != nil {
			t.Errorf("decode body: %v", err)
		}
		w.Header().Set("Content-Type", "application/json")
		w.Write([]byte(`{"id":"gen-vc-1","object":"chat.completion","model":"openai/gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}`))
	}))
	t.Cleanup(up.Close)

	// Host-based detection confirms Vercel is never treated as OpenRouter.
	preset := config.ProviderConfig{Type: "vercel", Managed: true}
	config.ApplyProviderPreset(&preset)
	pPreset, err := New("vercel", preset)
	if err != nil {
		t.Fatalf("New(vercel preset): %v", err)
	}
	if pPreset.IsOpenRouter() || pPreset.UsesOpenRouter() {
		t.Fatalf("Vercel preset detected as OpenRouter: IsOpenRouter=%v UsesOpenRouter=%v", pPreset.IsOpenRouter(), pPreset.UsesOpenRouter())
	}

	p, err := New("vercel", config.ProviderConfig{
		Type:      "vercel",
		BaseURL:   up.URL,
		APIFormat: "openai",
		APIKey:    "synthetic-vercel-key",
		Managed:   true,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	if p.IsOpenRouter() || p.UsesOpenRouter() {
		t.Fatalf("Vercel provider detected as OpenRouter")
	}

	req := &models.ChatCompletionRequest{
		Model:    "openai/gpt-4o",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	}
	if _, err := p.ChatCompletion(context.Background(), req); err != nil {
		t.Fatalf("ChatCompletion: %v", err)
	}
	for _, forbidden := range []string{"provider", "usage", "plugins", "transforms", "route"} {
		if _, present := rawBody[forbidden]; present {
			t.Errorf("OpenRouter body field %q was sent to Vercel host: %v", forbidden, rawBody)
		}
	}
}

func TestVercelTeamBalance402MapsToFailClosed503(t *testing.T) {
	for _, tc := range []struct {
		name       string
		body       string
		retryAfter string
		wantSec    int
	}{
		{
			name:    "zero team balance default retry-after",
			body:    `{"error":{"message":"Insufficient team credits","type":"payment_required","code":"insufficient_balance"}}`,
			wantSec: 30,
		},
		{
			name:       "budget exceeded preserves retry-after",
			body:       `{"error":{"message":"Quota exceeded","type":"quota_for_entity_exceeded","code":"quota_for_entity_exceeded"}}`,
			retryAfter: "45",
			wantSec:    45,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if tc.retryAfter != "" {
					w.Header().Set("Retry-After", tc.retryAfter)
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusPaymentRequired)
				w.Write([]byte(tc.body))
			}))
			t.Cleanup(up.Close)

			p, err := New("vercel", config.ProviderConfig{
				Type:      "vercel",
				BaseURL:   up.URL,
				APIFormat: "openai",
				APIKey:    "synthetic-vercel-key",
				Managed:   true,
			})
			if err != nil {
				t.Fatalf("New: %v", err)
			}

			_, callErr := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model:    "openai/gpt-4o",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			})
			var apiErr *models.APIError
			if !errors.As(callErr, &apiErr) {
				t.Fatalf("err = %v, want *models.APIError", callErr)
			}
			if apiErr.Status != http.StatusServiceUnavailable {
				t.Errorf("Status = %d, want 503", apiErr.Status)
			}
			if apiErr.Code != "managed_billing_unavailable" {
				t.Errorf("Code = %q, want managed_billing_unavailable (never managed_credits_exhausted)", apiErr.Code)
			}
			if apiErr.RetryAfterSec != tc.wantSec {
				t.Errorf("RetryAfterSec = %d, want %d", apiErr.RetryAfterSec, tc.wantSec)
			}
			if !apiErr.ProviderRejected {
				t.Error("ProviderRejected = false, want true so managed hold is voided")
			}
			if apiErr.ProviderStatus != 0 {
				t.Errorf("ProviderStatus = %d, want 0 so server does not rewrite managed_billing_unavailable", apiErr.ProviderStatus)
			}
			if apiErr.UpstreamStatus != http.StatusPaymentRequired {
				t.Errorf("UpstreamStatus = %d, want 402", apiErr.UpstreamStatus)
			}
			if strings.Contains(apiErr.Message, "Insufficient team credits") {
				t.Errorf("upstream balance detail leaked into client message: %q", apiErr.Message)
			}
		})
	}
}

func TestVercelKey401And403MapToFailClosed503(t *testing.T) {
	for _, status := range []int{http.StatusUnauthorized, http.StatusForbidden} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(status)
				w.Write([]byte(`{"error":{"message":"bad key or tier block","type":"authentication_error"}}`))
			}))
			t.Cleanup(up.Close)

			p, err := New("vercel", config.ProviderConfig{
				Type:      "vercel",
				BaseURL:   up.URL,
				APIFormat: "openai",
				APIKey:    "synthetic-vercel-key",
				Managed:   true,
			})
			if err != nil {
				t.Fatalf("New: %v", err)
			}

			// Non-streaming path.
			_, callErr := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model:    "openai/gpt-4o",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			})
			assertManagedVercel503(t, callErr, status)

			// Streaming path.
			_, errCh := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model:    "openai/gpt-4o",
				Stream:   true,
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			})
			streamErr := <-errCh
			assertManagedVercel503(t, streamErr, status)

			// BYOK (non-managed) Vercel still passes through normal provider errors.
			pBYOK, err := New("vercel-byok", config.ProviderConfig{
				Type:      "vercel",
				BaseURL:   up.URL,
				APIFormat: "openai",
				APIKey:    "synthetic-byok-key",
				Managed:   false,
			})
			if err != nil {
				t.Fatalf("New(byok): %v", err)
			}
			_, byokErr := pBYOK.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model:    "openai/gpt-4o",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			})
			var byokAPI *models.APIError
			if !errors.As(byokErr, &byokAPI) || byokAPI.Status != status || byokAPI.Code == "managed_billing_unavailable" {
				t.Errorf("BYOK Vercel %d got %+v, want normal provider %d", status, byokAPI, status)
			}
		})
	}
}

func assertManagedVercel503(t *testing.T, err error, upstreamStatus int) {
	t.Helper()
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("err = %v, want *models.APIError", err)
	}
	if apiErr.Status != http.StatusServiceUnavailable {
		t.Errorf("Status = %d, want 503", apiErr.Status)
	}
	if apiErr.Code != "managed_billing_unavailable" {
		t.Errorf("Code = %q, want managed_billing_unavailable", apiErr.Code)
	}
	if apiErr.RetryAfterSec <= 0 && apiErr.RetryAfter == "" {
		t.Error("expected Retry-After on fail-closed 503")
	}
	if !apiErr.ProviderRejected || apiErr.ProviderStatus != 0 || apiErr.UpstreamStatus != upstreamStatus {
		t.Errorf("flags = (ProviderRejected=%v, ProviderStatus=%d, UpstreamStatus=%d), want (true, 0, %d)",
			apiErr.ProviderRejected, apiErr.ProviderStatus, apiErr.UpstreamStatus, upstreamStatus)
	}
}
