package server

import (
	"context"
	"encoding/json"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// OME-1804: Model/policy refusals (such as OpenRouter HTTP 403 "Model ... is banned"
// or content policy blocks) must NOT increment upstream provider health failure counts.
func TestOME1804_ModelPolicyRefusalsExcludedFromProviderHealth(t *testing.T) {
	hm := routing.NewHealthMonitor(routing.NewLatencyTracker(0.3), nil)
	hm.RecordSuccess("openrouter")

	policyErr := &models.APIError{
		Status:         http.StatusForbidden,
		ProviderStatus: http.StatusForbidden,
		Type:           models.ErrTypeUpstream,
		Code:           "provider_403",
		Message:        "Model openai/banned-model is banned for this region",
	}
	hm.RecordError("openrouter", policyErr)

	contentFilterErr := &models.APIError{
		Status:         http.StatusBadRequest,
		ProviderStatus: http.StatusBadRequest,
		Type:           models.ErrTypeInvalidRequest,
		Code:           "content_policy_violation",
		Message:        "Your request was rejected by the safety system",
	}
	hm.RecordError("openrouter", contentFilterErr)

	h := hm.GetHealth("openrouter")
	if h.ErrorCount != 0 {
		t.Fatalf("ErrorCount after model/policy refusals = %d, want 0", h.ErrorCount)
	}
	if h.RequestCount != 1 {
		t.Fatalf("RequestCount = %d, want 1 (only the real success)", h.RequestCount)
	}

	// Verify recordProviderOutcome also skips model/policy refusals while counting genuine 502s.
	cfg := config.DefaultConfig()
	cfg.Providers["openrouter"] = config.ProviderConfig{APIFormat: "openai", BaseURL: "http://127.0.0.1:1", APIKey: "k", Models: []string{"m"}}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	prov, _ := reg.GetProvider("openrouter")
	handlers := &Handlers{registry: reg, healthMonitor: hm}
	handlers.recordProviderOutcome(context.Background(), prov, 50*time.Millisecond, policyErr)
	if got := hm.GetHealth("openrouter").ErrorCount; got != 0 {
		t.Fatalf("recordProviderOutcome incremented ErrorCount to %d for model policy refusal", got)
	}
	handlers.recordProviderOutcome(context.Background(), prov, 50*time.Millisecond, models.ErrUpstreamProvider(http.StatusBadGateway, "upstream 502"))
	if got := hm.GetHealth("openrouter").ErrorCount; got != 1 {
		t.Fatalf("recordProviderOutcome ErrorCount after real 502 = %d, want 1", got)
	}
}

// OME-1521: GET /v1/models for a model-restricted key must hide "auto",
// GET /v1/models/auto must return 404, and every listed model must succeed on
// POST /v1/chat/completions.
func TestOME1521_ScopedKeyDiscoveryListsOnlyCallableModelsAndEveryListedModelWorks(t *testing.T) {
	srv := r7omModelsServer(t)

	// 1. GET /v1/models for r7omOneModelKey (restricted to ["m-chat"])
	w := r7omGet(srv, "/v1/models", r7omOneModelKey)
	if w.Code != http.StatusOK {
		t.Fatalf("GET /v1/models = %d %s, want 200", w.Code, w.Body.String())
	}
	var resp struct {
		Data []struct {
			ID string `json:"id"`
		} `json:"data"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decode /v1/models: %v", err)
	}
	if len(resp.Data) != 1 || resp.Data[0].ID != "m-chat" {
		t.Fatalf("listed models = %+v, want strictly [{ID:m-chat}] without auto", resp.Data)
	}

	// 2. GET /v1/models/auto returns 404.
	if wAuto := r7omGet(srv, "/v1/models/auto", r7omOneModelKey); wAuto.Code != http.StatusNotFound {
		t.Fatalf("GET /v1/models/auto = %d, want 404", wAuto.Code)
	}

	// 3. Every listed model succeeds when called on POST /v1/chat/completions.
	for _, m := range resp.Data {
		if code := r7omChatAs(srv, r7omOneModelKey, m.ID); code != http.StatusOK {
			t.Fatalf("POST /v1/chat/completions for listed model %q = %d, want 200", m.ID, code)
		}
	}

	// 4. Calling "auto" with the restricted key is still refused with 403.
	if code := r7omChatAs(srv, r7omOneModelKey, "auto"); code != http.StatusForbidden {
		t.Fatalf("POST /v1/chat/completions for disallowed auto = %d, want 403", code)
	}
}

// OME-1797: Plain-Handle content routes carry explicit non-enforceable /
// pass-through registration contracts in InspectionInventory (fail-closed under
// Enforce policies, pass-through when unselected).
func TestOME1797_PlainHandleContentRoutesCarryExplicitInspectionContract(t *testing.T) {
	cfg := config.DefaultConfig()
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil)
	defer srv.asyncWorker.Stop()

	byKey := map[string]RouteInspection{}
	for _, row := range srv.InspectionInventory() {
		byKey[row.Method+" "+row.Pattern] = row
	}
	plainContentRoutes := []string{
		"POST /v1/images/generations",
		"POST /v1/audio/transcriptions",
		"POST /v1/audio/translations",
		"POST /v1/rerank",
		"POST /v1/systemone",
		"POST /v1/decisions",
		"POST /v1/files",
		"POST /v1/messages/count_tokens",
		"POST /v1/search",
		"POST /v1/ocr",
		"POST /v1/videos",
	}
	for _, key := range plainContentRoutes {
		row, ok := byKey[key]
		if !ok {
			t.Fatalf("route %q missing from InspectionInventory", key)
		}
		if row.Contract.Input != models.InspectionUnknown || row.Contract.Output != models.InspectionUnknown {
			t.Fatalf("route %q contract = %+v, want explicit unknown (non-enforceable) contract", key, row.Contract)
		}
		if strings.TrimSpace(row.Contract.Reason) == "" {
			t.Fatalf("route %q has empty contract reason", key)
		}
	}
}
