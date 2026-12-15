package modeldb

import (
	"context"
	"math"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestRuntimeRefreshFromBytesAndOverridesPreserved(t *testing.T) {
	t.Cleanup(ResetRuntimeModels)

	payload := []byte(`{
		"gpt-7-preview": {
			"litellm_provider": "openai",
			"mode": "chat",
			"max_input_tokens": 2000000,
			"max_output_tokens": 256000,
			"input_cost_per_token": 0.000003,
			"output_cost_per_token": 0.000015,
			"supports_function_calling": true,
			"supports_vision": true,
			"supports_reasoning": true
		},
		"gpt-6.2-sol": {
			"litellm_provider": "openai",
			"mode": "chat",
			"max_input_tokens": 1050000,
			"max_output_tokens": 128000,
			"input_cost_per_token": 0.0000015,
			"output_cost_per_token": 0.0000075,
			"supports_function_calling": true,
			"supports_vision": true,
			"supports_reasoning": true
		}
	}`)

	meta, err := ApplyRuntimeLiteLLM(payload, "inline-test")
	if err != nil {
		t.Fatalf("ApplyRuntimeLiteLLM failed: %v", err)
	}
	if meta.Source != "inline-test" || meta.Loaded == 0 || meta.RefreshedAt.IsZero() {
		t.Fatalf("unexpected refresh meta: %+v", meta)
	}

	customIn := 9.99 / 1_000_000
	db := New(BaseModels(), map[string]ModelOverride{
		"gpt-7-preview": {
			Pricing: &PricingOverride{InputPerToken: &customIn},
		},
	})

	// New model is present and config override wins over refreshed price.
	m7, ok := db.Get("gpt-7-preview")
	if !ok {
		t.Fatal("gpt-7-preview missing after runtime refresh")
	}
	if math.Abs(m7.Pricing.InputPerToken-customIn) > 1e-12 {
		t.Errorf("override not preserved: got %g, want %g", m7.Pricing.InputPerToken, customIn)
	}
	if math.Abs(m7.Pricing.OutputPerToken-15e-6) > 1e-12 {
		t.Errorf("non-overridden output price = %g, want 15e-6", m7.Pricing.OutputPerToken)
	}

	// Refreshed table price takes precedence over static frontier spec for gpt-6.2-sol.
	m62, ok := db.Get("gpt-6.2-sol")
	if !ok {
		t.Fatal("gpt-6.2-sol missing")
	}
	if math.Abs(m62.Pricing.InputPerToken-1.5e-6) > 1e-12 {
		t.Errorf("refreshed gpt-6.2-sol price = %g, want 1.5e-6 (table must beat static frontier spec)", m62.Pricing.InputPerToken)
	}

	// Malformed refresh leaves active table untouched.
	if _, err := ApplyRuntimeLiteLLM([]byte(`not json`), "bad"); err == nil {
		t.Fatal("expected error for malformed JSON")
	}
	if _, err := ApplyRuntimeLiteLLM([]byte(`{}`), "empty"); err == nil {
		t.Fatal("expected error for empty priced model map")
	}
	if _, ok := BaseModels()["gpt-7-preview"]; !ok {
		t.Fatal("failed refresh clobbered active runtime table")
	}
}

func TestRuntimeRefreshFromFileAndURL(t *testing.T) {
	t.Cleanup(ResetRuntimeModels)

	sample := `{"claude-opus-6":{"litellm_provider":"anthropic","mode":"chat","max_input_tokens":2000000,"max_output_tokens":256000,"input_cost_per_token":0.000004,"output_cost_per_token":0.00002,"supports_function_calling":true,"supports_vision":true,"supports_reasoning":true}}`

	// File refresh
	p := filepath.Join(t.TempDir(), "litellm.json")
	if err := os.WriteFile(p, []byte(sample), 0o600); err != nil {
		t.Fatal(err)
	}
	meta, err := RefreshFromFile(p)
	if err != nil {
		t.Fatalf("RefreshFromFile: %v", err)
	}
	if !strings.HasPrefix(meta.Source, "file:") {
		t.Errorf("unexpected file source: %s", meta.Source)
	}
	if _, ok := BaseModels()["claude-opus-6"]; !ok {
		t.Fatal("claude-opus-6 missing after file refresh")
	}

	// Default client rejects plain HTTP / loopback SSRF
	if _, err := RefreshFromURL(context.Background(), "http://127.0.0.1:8080/models.json", nil); err == nil {
		t.Fatal("expected default client to reject non-https/loopback URL")
	}
	if _, err := RefreshFromURL(context.Background(), "https://127.0.0.1/models.json", nil); err == nil {
		t.Fatal("expected default client to reject loopback HTTPS URL")
	}

	// Custom test client succeeds against httptest server
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"gemini-5-alpha":{"litellm_provider":"gemini","mode":"chat","max_input_tokens":2097152,"max_output_tokens":131072,"input_cost_per_token":0.000002,"output_cost_per_token":0.00001,"supports_function_calling":true,"supports_vision":true}}`))
	}))
	defer srv.Close()

	meta, err = RefreshFromURL(context.Background(), srv.URL, srv.Client())
	if err != nil {
		t.Fatalf("RefreshFromURL with test client: %v", err)
	}
	if meta.Source != "url:"+srv.URL {
		t.Errorf("unexpected url source: %s", meta.Source)
	}
	if _, ok := BaseModels()["gemini-5-alpha"]; !ok {
		t.Fatal("gemini-5-alpha missing after URL refresh")
	}
}
