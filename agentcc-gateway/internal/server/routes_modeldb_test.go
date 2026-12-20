package server

import (
	"encoding/json"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestModelDBRuntimeRefreshAdminEndpoint(t *testing.T) {
	t.Cleanup(modeldb.ResetRuntimeModels)

	cfg := config.DefaultConfig()
	cfg.Admin.Token = "modeldb-admin-secret"
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	mdbPtr := testModelDBPtr()
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, mdbPtr, tenant.NewStore(), nil)

	// 1. Unauthenticated request is rejected.
	req := httptest.NewRequest(http.MethodPost, "/-/modeldb/refresh", strings.NewReader(`{}`))
	w := httptest.NewRecorder()
	srv.router.ServeHTTP(w, req)
	if w.Code != http.StatusUnauthorized {
		t.Fatalf("unauthenticated POST /-/modeldb/refresh = %d, want 401", w.Code)
	}

	// 2. Inline LiteLLM JSON atomically updates ModelDB pricing and adds new models.
	inlinePayload := `{
		"gpt-6.5-hotreload": {
			"litellm_provider": "openai",
			"mode": "chat",
			"max_input_tokens": 1500000,
			"max_output_tokens": 131072,
			"input_cost_per_token": 0.0000025,
			"output_cost_per_token": 0.0000125,
			"supports_function_calling": true,
			"supports_vision": true,
			"supports_reasoning": true
		}
	}`
	req = httptest.NewRequest(http.MethodPost, "/-/modeldb/refresh", strings.NewReader(inlinePayload))
	req.Header.Set("Authorization", "Bearer modeldb-admin-secret")
	w = httptest.NewRecorder()
	srv.router.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("inline refresh = %d: %s", w.Code, w.Body.String())
	}
	var resp struct {
		Status      string `json:"status"`
		Source      string `json:"source"`
		TotalModels int    `json:"total_models"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decode refresh response: %v", err)
	}
	if resp.Status != "refreshed" || resp.Source != "inline" || resp.TotalModels == 0 {
		t.Fatalf("unexpected refresh response: %+v", resp)
	}
	info, ok := mdbPtr.Load().Get("gpt-6.5-hotreload")
	if !ok {
		t.Fatal("gpt-6.5-hotreload not visible in live ModelDB after refresh")
	}
	if math.Abs(info.Pricing.InputPerMTok()-2.5) > 1e-6 || math.Abs(info.Pricing.OutputPerMTok()-12.5) > 1e-6 {
		t.Errorf("unexpected refreshed pricing: %.4f/%.4f", info.Pricing.InputPerMTok(), info.Pricing.OutputPerMTok())
	}

	// 3. Invalid payload returns 400 and does NOT clobber the active ModelDB.
	req = httptest.NewRequest(http.MethodPost, "/-/modeldb/refresh", strings.NewReader(`not-json`))
	req.Header.Set("Authorization", "Bearer modeldb-admin-secret")
	w = httptest.NewRecorder()
	srv.router.ServeHTTP(w, req)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("bad payload = %d, want 400", w.Code)
	}
	if _, ok := mdbPtr.Load().Get("gpt-6.5-hotreload"); !ok {
		t.Fatal("failed refresh clobbered live ModelDB")
	}

	// 4. URL refresh via control envelope works with configured HTTP client.
	feed := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"claude-opus-6-url":{"litellm_provider":"anthropic","mode":"chat","max_input_tokens":1000000,"max_output_tokens":128000,"input_cost_per_token":0.000004,"output_cost_per_token":0.00002,"supports_function_calling":true,"supports_vision":true}}`))
	}))
	defer feed.Close()
	srv.modelDBHTTPClient = feed.Client()

	req = httptest.NewRequest(http.MethodPost, "/-/modeldb/refresh", strings.NewReader(`{"url":"`+feed.URL+`"}`))
	req.Header.Set("Authorization", "Bearer modeldb-admin-secret")
	w = httptest.NewRecorder()
	srv.router.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("url refresh = %d: %s", w.Code, w.Body.String())
	}
	if _, ok := mdbPtr.Load().Get("claude-opus-6-url"); !ok {
		t.Fatal("claude-opus-6-url not visible in live ModelDB after URL refresh")
	}
}
