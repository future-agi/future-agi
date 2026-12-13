package keyscope

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
)

// TestSandboxEphemeralKeyBudgetAndScopeEnforced verifies that a per-run
// sandbox key minted with metadata {"scopes": "models", "budget_limit_usd": "0.01",
// "budget_period": "grant"} and no org_id is accepted by the admin metadata
// validator, admitted by the key gate on model routes, refused on /mcp (403),
// and refused on further model calls once $0.01 is spent (402).
func TestSandboxEphemeralKeyBudgetAndScopeEnforced(t *testing.T) {
	metadata := map[string]string{
		"scopes":           "models",
		"budget_limit_usd": "0.01",
		"budget_period":    "grant",
		"scope":            "simulate_sandbox",
		"run_id":           "reading-test-1",
		"ephemeral":        "true",
		"max_spend_usd":    "0.01",
	}
	if bad := auth.NotPlatformSetMetadata(metadata); len(bad) != 0 {
		t.Fatalf("expected sandbox metadata to be accepted by gateway admin API, rejected: %v", bad)
	}

	store := auth.NewKeyStore(config.AuthConfig{Enabled: true})
	created, rawKey := store.Create(
		"sandbox-reading-test-1",
		"simulate-sandbox",
		[]string{"openai/gpt-4o-mini"},
		nil,
		metadata,
	)
	if created == nil || rawKey == "" {
		t.Fatalf("expected Create to return a minted sandbox key")
	}

	// Key gate admits POST /v1/chat/completions, POST /v1/messages, and POST /v1/messages/count_tokens, and refuses POST /mcp.
	for _, modelPath := range []string{"/v1/messages", "/v1/messages/count_tokens"} {
		msgGate := middleware.KeyAuthScoped(store, true, nil, middleware.KeyScopes{MCPRoot: "/mcp"})
		msgRec := httptest.NewRecorder()
		msgGate(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusOK)
		})).ServeHTTP(msgRec, withKey(httptest.NewRequest(http.MethodPost, modelPath, nil), rawKey))
		if msgRec.Code != http.StatusOK {
			t.Fatalf("expected models-only sandbox key on POST %s to get 200, got %d", modelPath, msgRec.Code)
		}
	}
	ctx := admitted(t, store, rawKey)
	mcpGate := middleware.KeyAuthScoped(store, true, nil, middleware.KeyScopes{MCPRoot: "/mcp"})
	mcpRec := httptest.NewRecorder()
	mcpGate(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	})).ServeHTTP(mcpRec, withKey(httptest.NewRequest(http.MethodPost, "/mcp", nil), rawKey))
	if mcpRec.Code != http.StatusForbidden {
		t.Fatalf("expected models-only sandbox key on /mcp to get 403, got %d", mcpRec.Code)
	}

	p := New(store, ks.NewSpend(nil))

	// First model call under $0.01 grant budget passes.
	rc1 := rcFor(created)
	if res := p.ProcessRequest(ctx, rc1); res.Error != nil {
		t.Fatalf("expected first model call under budget to pass, got %v", res.Error)
	}
	rc1.Metadata["cost"] = "0.01"
	p.ProcessResponse(ctx, rc1)

	// Second model call once $0.01 is spent must be refused 402 agent_key_budget_exhausted.
	rc2 := rcFor(created)
	res2 := p.ProcessRequest(ctx, rc2)
	if res2.Error == nil {
		t.Fatalf("expected second model call after $0.01 spend to be refused")
	}
	status, code, _ := refusal(t, res2.Error)
	if status != http.StatusPaymentRequired || code != ks.CodeBudgetExhausted {
		t.Fatalf("expected 402 %q, got %d %q", ks.CodeBudgetExhausted, status, code)
	}

	// Unadmitted pipeline call (missing key gate identity) is refused 403.
	resUnadmitted := p.ProcessRequest(context.Background(), rcFor(created))
	if resUnadmitted.Error == nil {
		t.Fatalf("expected unadmitted scoped key to be refused")
	}
	uStatus, uCode, _ := refusal(t, resUnadmitted.Error)
	if uStatus != http.StatusForbidden || uCode != ks.CodeScopeDenied {
		t.Fatalf("expected 403 %q, got %d %q", ks.CodeScopeDenied, uStatus, uCode)
	}
}
