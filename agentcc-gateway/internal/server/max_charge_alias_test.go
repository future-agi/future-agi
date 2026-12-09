package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestMaxChargeHeaderAliasParsingAndConflict(t *testing.T) {
	h := &Handlers{}

	t.Run("x-agentcc-max-charge sets MaxCostUSD", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
		req.Header.Set("x-agentcc-max-charge", "0.25")
		if err := h.parseAgentContext(rc, req, &models.ChatCompletionRequest{}); err != nil {
			t.Fatalf("parseAgentContext error = %v", err)
		}
		if rc.Agent.MaxCostUSD == nil || *rc.Agent.MaxCostUSD != 0.25 {
			t.Fatalf("MaxCostUSD = %v, want 0.25", rc.Agent.MaxCostUSD)
		}
	})

	t.Run("x-omega-max-charge sets MaxCostUSD", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
		req.Header.Set("x-omega-max-charge", "0.75")
		if err := h.parseAgentContext(rc, req, &models.ChatCompletionRequest{}); err != nil {
			t.Fatalf("parseAgentContext error = %v", err)
		}
		if rc.Agent.MaxCostUSD == nil || *rc.Agent.MaxCostUSD != 0.75 {
			t.Fatalf("MaxCostUSD = %v, want 0.75", rc.Agent.MaxCostUSD)
		}
	})

	t.Run("metadata.agent.max_charge sets MaxCostUSD", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
		chatReq := &models.ChatCompletionRequest{
			Extra: map[string]json.RawMessage{
				"metadata": json.RawMessage(`{"agent":{"max_charge":"0.5"}}`),
			},
		}
		if err := h.parseAgentContext(rc, req, chatReq); err != nil {
			t.Fatalf("parseAgentContext error = %v", err)
		}
		if rc.Agent.MaxCostUSD == nil || *rc.Agent.MaxCostUSD != 0.5 {
			t.Fatalf("MaxCostUSD = %v, want 0.5", rc.Agent.MaxCostUSD)
		}
	})

	t.Run("matching max-cost-usd and max-charge succeeds", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
		req.Header.Set("x-agentcc-max-cost-usd", "0.25")
		req.Header.Set("x-agentcc-max-charge", "0.25")
		if err := h.parseAgentContext(rc, req, &models.ChatCompletionRequest{}); err != nil {
			t.Fatalf("matching headers should succeed, got %v", err)
		}
	})

	t.Run("conflicting max-cost-usd and max-charge returns 400 conflict", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
		req.Header.Set("x-agentcc-max-cost-usd", "0.25")
		req.Header.Set("x-agentcc-max-charge", "0.50")
		err := h.parseAgentContext(rc, req, &models.ChatCompletionRequest{})
		if err == nil || err.Status != http.StatusBadRequest || err.Code != "agent_header_conflict" {
			t.Fatalf("conflict err = %+v, want 400 agent_header_conflict", err)
		}
	})

	t.Run("negative x-agentcc-max-charge rejected as invalid", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
		req.Header.Set("x-agentcc-max-charge", "-1")
		err := h.parseAgentContext(rc, req, &models.ChatCompletionRequest{})
		if err == nil || err.Status != http.StatusBadRequest || err.Code != "agent_header_invalid" {
			t.Fatalf("invalid err = %+v, want 400 agent_header_invalid", err)
		}
	})

	t.Run("capGateBatchSubmit refuses x-agentcc-max-charge", func(t *testing.T) {
		req := httptest.NewRequest(http.MethodPost, "/-/batches", nil)
		req.Header.Set("x-agentcc-max-charge", "0.10")
		if err := capGateBatchSubmit(req); err == nil || err.Status != http.StatusPaymentRequired {
			t.Fatalf("capGateBatchSubmit = %+v, want 402 refusal", err)
		}
	})
}

func TestMaxChargeHeaderEnforcedEndToEnd(t *testing.T) {
	up := startHookUpstream(t, 0)
	ht := r7BudgetGateway(t, up.URL, nil)
	w := r7BudgetChat(t, ht, r7BudgetKey, r7BudgetBody, "x-agentcc-max-charge", "0.0000001")
	if w.Code != http.StatusPaymentRequired {
		t.Fatalf("x-agentcc-max-charge too-low status = %d, want 402; body=%s", w.Code, w.Body.String())
	}
	if len(up.received()) != 0 {
		t.Fatalf("upstream called %d times despite max-charge refusal, want 0", len(up.received()))
	}
	wOK := r7BudgetChat(t, ht, r7BudgetKey, r7BudgetBody, "x-agentcc-max-charge", "10")
	if wOK.Code != http.StatusOK {
		t.Fatalf("x-agentcc-max-charge sufficient status = %d, want 200; body=%s", wOK.Code, wOK.Body.String())
	}
}
