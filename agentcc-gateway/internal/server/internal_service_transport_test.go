package server

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestInternalServiceStreamKeepsTheNamedHoldAndAudit(t *testing.T) {
	g, probe := identGateway(t, nil)
	var logs bytes.Buffer
	old := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&logs, nil)))
	t.Cleanup(func() { slog.SetDefault(old) })
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"openai/gpt-6-sol","stream":true,"messages":[{"role":"user","content":"hello"}]}`))
	r.Header.Set("Idempotency-Key", nextInternalServiceTestKey())
	r.Header.Set("Authorization", "Bearer "+identTestBearer)
	r.Header.Set("X-Org-Id", "org-named")
	r.Header.Set("x-agentcc-billing-mode", "managed")
	w := httptest.NewRecorder()
	g.srv.internalServer.Handler.ServeHTTP(w, r)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "[DONE]") || !w.Flushed {
		t.Fatalf("stream failed: %d %s", w.Code, w.Body.String())
	}
	probe.mu.Lock()
	if !probe.held || probe.funded || probe.org != "org-named" {
		t.Error("stream did not hold on the named org")
	}
	probe.mu.Unlock()
	rows := 0
	for _, line := range strings.Split(strings.TrimSpace(logs.String()), "\n") {
		var row map[string]any
		if err := json.Unmarshal([]byte(line), &row); err != nil {
			t.Fatal(err)
		}
		if row["msg"] == "internal_service_request" {
			rows++
			if row["request_id"] != w.Header().Get("x-agentcc-request-id") || row["org"] != "org-named" || row["model"] != identTestModel || row["billing_mode"] != "managed" || row["outcome"] != "accepted" {
				t.Fatal("audit does not describe the streamed inference call")
			}
		}
	}
	if rows != 1 || strings.Contains(logs.String(), identTestBearer) || strings.Contains(w.Body.String(), identTestBearer) {
		t.Fatal("stream produced duplicate audit rows or exposed the credential")
	}
	if g.account(t, "org-named").SpentMicros <= 0 || len(g.outbox("org-named")) != 1 {
		t.Fatal("stream did not settle exactly once")
	}
}

func TestInternalServiceLicenseModeDoesNotBecomePlatformFunded(t *testing.T) {
	g, probe := identGateway(t, func(cfg *config.Config) { cfg.LicenseAuth.Enabled = true })
	w := identCall(g.srv.internalServer.Handler, "org-named", "managed")
	if w.Code != http.StatusOK {
		t.Fatalf("operator service identity was treated as a license token: %d %s", w.Code, w.Body.String())
	}
	probe.mu.Lock()
	defer probe.mu.Unlock()
	if !probe.held || probe.funded || probe.org != "org-named" {
		t.Fatal("license mode changed service billing authority")
	}
}

func TestInternalServiceZeroBalanceDoesNotDispatchOrSettle(t *testing.T) {
	g, _ := identGateway(t, nil)
	g.ledger.SetMicros("org-named", 0)
	w := identCall(g.srv.internalServer.Handler, "org-named", "managed")
	if w.Code != http.StatusPaymentRequired {
		t.Fatalf("zero balance returned %d %s", w.Code, w.Body.String())
	}
	if g.managed.calls() != 0 || g.operator.calls() != 0 || len(g.outbox("org-named")) != 0 {
		t.Fatal("zero-balance request dispatched or settled")
	}
}

func TestInternalServiceBodyCannotOverrideBillingIdentity(t *testing.T) {
	g, probe := identGateway(t, nil)
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"openai/gpt-6-sol","messages":[{"role":"user","content":"hi"}],"metadata":{"org_id":"org-m","key_org_id":"org-m","key_billing":"platform_funded"}}`))
	r.Header.Set("Idempotency-Key", nextInternalServiceTestKey())
	r.Header.Set("Authorization", "Bearer "+identTestBearer)
	r.Header.Set("X-Org-Id", "org-named")
	r.Header.Set("x-agentcc-billing-mode", "managed")
	w := httptest.NewRecorder()
	g.srv.internalServer.Handler.ServeHTTP(w, r)
	if w.Code != http.StatusOK {
		t.Fatalf("managed request returned %d %s", w.Code, w.Body.String())
	}
	probe.mu.Lock()
	defer probe.mu.Unlock()
	if probe.org != "org-named" || probe.funded || !probe.held || g.account(t, "org-m").SpentMicros != 0 {
		t.Fatal("caller metadata overrode the service principal")
	}
}

func TestInternalServicePublicRefusalPrecedesPreflightAndConfigParsing(t *testing.T) {
	g, _ := identGateway(t, func(cfg *config.Config) { cfg.CORS.Enabled = true })
	for _, method := range []string{http.MethodPost, http.MethodOptions} {
		r := httptest.NewRequest(method, "/v1/chat/completions", nil)
		r.Header.Set("Idempotency-Key", nextInternalServiceTestKey())
		r.Header.Set("Authorization", "Bearer "+identTestBearer)
		r.Header.Set("x-agentcc-config", "{")
		r.Header.Set("Origin", "https://example.invalid")
		r.Header.Set("Access-Control-Request-Method", http.MethodPost)
		r.Header.Set("X-Internal-Listener", "true")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, r)
		if w.Code != http.StatusUnauthorized || w.Header().Get("x-agentcc-request-id") == "" || w.Header().Get(models.HeaderDispatched) != "false" {
			t.Fatalf("public service request escaped 401: %d", w.Code)
		}
	}
}

func TestInternalServiceShutdownClosesBothListeners(t *testing.T) {
	g, _ := identGateway(t, nil)
	// Shutdown before Serve marks both http.Server instances shut down, so
	// neither can accidentally accept a late-starting listener afterward.
	if err := g.srv.shutdownListeners(context.Background()); err != nil {
		t.Fatal(err)
	}
	if err := g.srv.internalServer.ListenAndServe(); err != http.ErrServerClosed {
		t.Fatalf("internal listener remained startable after shutdown: %v", err)
	}
}

func TestInternalServiceAuthOffStillHoldsOnNamedOrg(t *testing.T) {
	g, probe := identGateway(t, func(cfg *config.Config) { cfg.Auth.Enabled = false })
	w := identCall(g.srv.internalServer.Handler, "org-named", "managed")
	if w.Code != http.StatusOK {
		t.Fatalf("service identity must not depend on ordinary auth: %d %s", w.Code, w.Body.String())
	}
	probe.mu.Lock()
	defer probe.mu.Unlock()
	if !probe.held || probe.funded || probe.org != "org-named" || len(g.outbox("org-named")) != 1 {
		t.Fatal("auth-off service request did not use the named ledger")
	}
}
