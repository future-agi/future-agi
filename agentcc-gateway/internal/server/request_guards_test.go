package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

func makeMetaJSON(n int, keyPrefix, val string) []byte {
	m := make(map[string]string, n)
	for i := 0; i < n; i++ {
		m[fmt.Sprintf("%s%d", keyPrefix, i)] = val
	}
	b, _ := json.Marshal(m)
	return b
}

func TestEnforceCallerMetadataLimits(t *testing.T) {
	okHandler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	mw := enforceCallerMetadataLimits(1 << 20)(okHandler)

	t.Run("64 header keys allowed", func(t *testing.T) {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("x-agentcc-metadata", string(makeMetaJSON(64, "k", "v")))
		rec := httptest.NewRecorder()
		mw.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", rec.Code, rec.Body.String())
		}
	})

	t.Run("65 header keys rejected 400 invalid_metadata", func(t *testing.T) {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("x-agentcc-metadata", string(makeMetaJSON(65, "k", "v")))
		rec := httptest.NewRecorder()
		mw.ServeHTTP(rec, req)
		if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "invalid_metadata") {
			t.Fatalf("status = %d body=%s, want 400 invalid_metadata", rec.Code, rec.Body.String())
		}
	})

	t.Run("65 body keys rejected 400 invalid_metadata", func(t *testing.T) {
		body := fmt.Sprintf(`{"model":"m","metadata":%s}`, string(makeMetaJSON(65, "k", "v")))
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		mw.ServeHTTP(rec, req)
		if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "invalid_metadata") {
			t.Fatalf("status = %d body=%s, want 400 invalid_metadata", rec.Code, rec.Body.String())
		}
	})

	t.Run("65-char key rejected on header and body", func(t *testing.T) {
		longKey := strings.Repeat("a", 65)
		hdrReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
		hdrReq.Header.Set("Content-Type", "application/json")
		hdrReq.Header.Set("x-agentcc-metadata", fmt.Sprintf(`{"%s":"v"}`, longKey))
		hdrRec := httptest.NewRecorder()
		mw.ServeHTTP(hdrRec, hdrReq)
		if hdrRec.Code != http.StatusBadRequest || !strings.Contains(hdrRec.Body.String(), "invalid_metadata") {
			t.Fatalf("header status = %d body=%s, want 400 invalid_metadata", hdrRec.Code, hdrRec.Body.String())
		}

		bodyReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(fmt.Sprintf(`{"metadata":{"%s":"v"}}`, longKey)))
		bodyReq.Header.Set("Content-Type", "application/json")
		bodyRec := httptest.NewRecorder()
		mw.ServeHTTP(bodyRec, bodyReq)
		if bodyRec.Code != http.StatusBadRequest || !strings.Contains(bodyRec.Body.String(), "invalid_metadata") {
			t.Fatalf("body status = %d body=%s, want 400 invalid_metadata", bodyRec.Code, bodyRec.Body.String())
		}
	})

	t.Run("oversized 10KB value rejected on header and body", func(t *testing.T) {
		bigVal := strings.Repeat("x", 10240)
		hdrReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
		hdrReq.Header.Set("Content-Type", "application/json")
		hdrReq.Header.Set("x-agentcc-metadata", fmt.Sprintf(`{"k":"%s"}`, bigVal))
		hdrRec := httptest.NewRecorder()
		mw.ServeHTTP(hdrRec, hdrReq)
		if hdrRec.Code != http.StatusBadRequest || !strings.Contains(hdrRec.Body.String(), "invalid_metadata") {
			t.Fatalf("header status = %d body=%s, want 400 invalid_metadata", hdrRec.Code, hdrRec.Body.String())
		}

		bodyReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(fmt.Sprintf(`{"metadata":{"k":"%s"}}`, bigVal)))
		bodyReq.Header.Set("Content-Type", "application/json")
		bodyRec := httptest.NewRecorder()
		mw.ServeHTTP(bodyRec, bodyReq)
		if bodyRec.Code != http.StatusBadRequest || !strings.Contains(bodyRec.Body.String(), "invalid_metadata") {
			t.Fatalf("body status = %d body=%s, want 400 invalid_metadata", bodyRec.Code, bodyRec.Body.String())
		}
	})
}

func TestRejectDisabledCORSPreflight(t *testing.T) {
	called := false
	mw := rejectDisabledCORSPreflight(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		called = true
		w.WriteHeader(http.StatusOK)
	}))
	req := httptest.NewRequest(http.MethodOptions, "/v1/chat/completions", nil)
	req.Header.Set("Origin", "https://origin.example.test")
	req.Header.Set("Access-Control-Request-Method", "POST")
	rec := httptest.NewRecorder()
	mw.ServeHTTP(rec, req)
	if rec.Code != http.StatusForbidden || called {
		t.Fatalf("status=%d called=%v, want 403 without calling next", rec.Code, called)
	}
}

func TestGuardrailErrorWritesHeaderAndUnknownModelReturns404(t *testing.T) {
	// 5c: guardrail block sets x-agentcc-guardrail-triggered header
	rec := httptest.NewRecorder()
	models.WriteError(rec, models.ErrGuardrailBlocked("pii", "blocked"))
	if rec.Code != http.StatusForbidden || rec.Header().Get("x-agentcc-guardrail-triggered") != "true" {
		t.Fatalf("guardrail status=%d header=%q, want 403 + true", rec.Code, rec.Header().Get("x-agentcc-guardrail-triggered"))
	}

	// 5a: unknown model returns 404 model_not_found
	reg, regErr := providers.NewRegistry(&config.Config{})
	if regErr != nil {
		t.Fatalf("NewRegistry: %v", regErr)
	}
	h := &Handlers{registry: reg}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	err := h.unavailableModelError(rc, "openai/gpt-does-not-exist")
	var apiErr *models.APIError
	if ok := (err != nil); !ok {
		t.Fatal("expected error")
	}
	apiErr, _ = err.(*models.APIError)
	if apiErr == nil || apiErr.Status != http.StatusNotFound || apiErr.Code != "model_not_found" {
		t.Fatalf("got %+v, want 404 model_not_found", apiErr)
	}

	// 5b: providerSupportsMultipleChoices rejects providers whose API format ignores n > 1
	if (&Handlers{}).providerSupportsMultipleChoices("openrouter", nil) {
		t.Fatal("openrouter should not report n > 1 support")
	}
	if !(&Handlers{}).providerSupportsMultipleChoices("openai", nil) {
		t.Fatal("openai should report n > 1 support")
	}

	// 6: operatorGuardrailSummary exposes config.yaml guardrail checks without secrets
	summary := operatorGuardrailSummary(&config.Config{
		Guardrails: config.GuardrailsConfig{
			Enabled: true,
			Rules: []config.GuardrailRuleConfig{
				{Name: "pii-detection", Stage: "pre", Action: "block", Config: map[string]interface{}{"api_key": "secret"}},
			},
		},
	})
	checks, _ := summary["checks"].([]map[string]interface{})
	if len(checks) != 1 || checks[0]["name"] != "pii-detection" || checks[0]["action"] != "block" {
		t.Fatalf("unexpected operator guardrail summary: %+v", summary)
	}
	if _, hasConfig := checks[0]["config"]; hasConfig {
		t.Fatal("operator guardrail summary must not leak rule config/secrets")
	}
}
