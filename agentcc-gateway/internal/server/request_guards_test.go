package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestEnforceCallerMetadataLimits(t *testing.T) {
	// 64 keys allowed, 65 rejected.
	okMap := make(map[string]string, 64)
	for i := 0; i < 64; i++ {
		okMap[fmt.Sprintf("k%d", i)] = "v"
	}
	okJSON, _ := json.Marshal(okMap)
	if err := validateCallerMetadataRaw(okJSON, "metadata"); err != nil {
		t.Fatalf("64 keys rejected unexpectedly: %v", err)
	}

	okMap["k64"] = "v"
	tooManyJSON, _ := json.Marshal(okMap)
	if err := validateCallerMetadataRaw(tooManyJSON, "metadata"); err == nil || err.Status != http.StatusBadRequest || err.Code != "invalid_metadata" {
		t.Fatalf("65 keys err = %+v, want 400 invalid_metadata", err)
	}

	// 65-char key rejected.
	longKeyJSON, _ := json.Marshal(map[string]string{strings.Repeat("a", 65): "v"})
	if err := validateCallerMetadataRaw(longKeyJSON, "x-agentcc-metadata"); err == nil || err.Status != http.StatusBadRequest || err.Code != "invalid_metadata" {
		t.Fatalf("65-char key err = %+v, want 400 invalid_metadata", err)
	}

	// 4097-byte value rejected.
	longValJSON, _ := json.Marshal(map[string]string{"k": strings.Repeat("x", 4097)})
	if err := validateCallerMetadataRaw(longValJSON, "metadata"); err == nil || err.Status != http.StatusBadRequest || err.Code != "invalid_metadata" {
		t.Fatalf("4097-byte val err = %+v, want 400 invalid_metadata", err)
	}
}

func TestUnknownModelReturns404NotFoundEvenWithProviderPrefix(t *testing.T) {
	cfg := config.DefaultConfig()
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	h := NewHandlers(reg, pipeline.NewEngine(), 1<<20, time.Second, time.Second, nil, nil, nil, nil, nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, nil, nil, auth.NewKeyStore(config.AuthConfig{}))
	rc := models.AcquireRequestContext()
	defer rc.Release()

	got := h.unavailableModelError(rc, "openai/gpt-does-not-exist-xyz")
	apiErr, ok := got.(*models.APIError)
	if !ok || apiErr.Status != http.StatusNotFound || apiErr.Code != "model_not_found" {
		t.Fatalf("unavailableModelError(unknown) = %+v, want 404 model_not_found", got)
	}
}

func TestWriteErrorSetsGuardrailTriggeredHeader(t *testing.T) {
	rr := httptest.NewRecorder()
	models.WriteError(rr, &models.APIError{
		Status:  http.StatusForbidden,
		Type:    models.ErrTypeGuardrail,
		Code:    "guardrail_blocked",
		Message: "blocked by policy",
	})
	if rr.Header().Get("x-agentcc-guardrail-triggered") != "true" {
		t.Fatalf("expected x-agentcc-guardrail-triggered=true, got %q", rr.Header().Get("x-agentcc-guardrail-triggered"))
	}
}

func TestSupportsMultiChoice(t *testing.T) {
	if !supportsMultiChoice("openai") || !supportsMultiChoice("azure") || !supportsMultiChoice("gemini") {
		t.Fatal("openai, azure, gemini should support n > 1")
	}
	if supportsMultiChoice("openrouter") || supportsMultiChoice("anthropic") {
		t.Fatal("openrouter and anthropic must reject n > 1")
	}

	orgCfg := &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"custom-vllm":     {APIFormat: "openai", Enabled: true},
			"custom-anth":     {APIFormat: "anthropic", Enabled: true},
			"openrouter":      {APIFormat: "openai", Enabled: true},
			"custom-vertexai": {APIFormat: "gemini", Enabled: true},
			"custom-blank":    {Enabled: true},
		},
	}
	cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"openai-prod":   {APIFormat: "openai"},
		"claude-prod":   {APIFormat: "anthropic"},
		"vllm-internal": {APIFormat: "openai"},
	}, false)
	for _, tc := range []struct {
		name  string
		cache *providers.OrgProviderCache
		want  bool
	}{
		{"custom-vllm", cache, true},
		{"custom-vertexai", cache, true},
		{"custom-anth", cache, false},
		{"openrouter", cache, false},
		{"custom-blank", cache, true}, // managed org provider: format inferred as openai
		{"openai-prod", cache, true},  // config.yaml provider, no org entry
		{"vllm-internal", cache, true},
		{"claude-prod", cache, false},
		{"unknown", cache, false},
		{"custom-vllm", nil, true},
		{"custom-anth", nil, false},
	} {
		if got := providerSupportsMultiChoice(tc.name, orgCfg, tc.cache); got != tc.want {
			t.Errorf("providerSupportsMultiChoice(%q, cache=%v) = %v, want %v", tc.name, tc.cache != nil, got, tc.want)
		}
	}
}

// n > 1 is decided by the resolved provider's api_format, not its configured
// name: an OpenAI-format provider named openai-prod keeps n, an
// Anthropic-format one is refused with 400 unsupported_parameter.
func TestChatCompletionMultiChoiceFollowsProviderAPIFormat(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/chat/completions" {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"data":[]}`))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"c1","object":"chat.completion","created":1,"model":"vllm-model","choices":[` +
			`{"index":0,"message":{"role":"assistant","content":"a"},"finish_reason":"stop"},` +
			`{"index":1,"message":{"role":"assistant","content":"b"},"finish_reason":"stop"}],` +
			`"usage":{"prompt_tokens":1,"completion_tokens":2,"total_tokens":3}}`))
	}))
	defer upstream.Close()

	cfg := config.DefaultConfig()
	cfg.Providers["openai-prod"] = config.ProviderConfig{
		APIFormat: "openai",
		APIKey:    "sk-test",
		BaseURL:   upstream.URL + "/v1",
		Models:    []string{"vllm-model"},
	}
	cfg.Providers["claude-prod"] = config.ProviderConfig{
		APIFormat: "anthropic",
		APIKey:    "sk-test",
		BaseURL:   upstream.URL,
		Models:    []string{"claude-model"},
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", reg, pipeline.NewEngine(), nil, nil, nil, nil, nil, nil, nil)

	send := func(model string) *httptest.ResponseRecorder {
		body := fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":"hi"}],"n":2}`, model)
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body))
		req.Header.Set("Content-Type", "application/json")
		rr := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rr, req)
		return rr
	}

	if rr := send("vllm-model"); rr.Code != http.StatusOK {
		t.Fatalf("openai-format provider openai-prod with n=2: status %d, body %s", rr.Code, rr.Body.String())
	} else if !strings.Contains(rr.Body.String(), `"index":1`) {
		t.Fatalf("openai-format provider openai-prod with n=2 lost the second choice: %s", rr.Body.String())
	}

	rr := send("claude-model")
	if rr.Code != http.StatusBadRequest || !strings.Contains(rr.Body.String(), "unsupported_parameter") {
		t.Fatalf("anthropic-format provider with n=2: status %d, body %s; want 400 unsupported_parameter", rr.Code, rr.Body.String())
	}
}

// Cancelling a non-stream chat completion
// mid-flight must record HTTP 499 client_cancelled (not 502 or 504) with IsError=false.
func TestNonStreamClientCancelLogs499ClientCancelled(t *testing.T) {
	upstreamStarted := make(chan struct{})
	var once sync.Once
	testDone := make(chan struct{})
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/chat/completions" {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"data":[]}`))
			return
		}
		once.Do(func() { close(upstreamStarted) })
		select {
		case <-r.Context().Done():
		case <-testDone:
		}
	}))
	defer upstream.Close()
	defer close(testDone)

	var logMu sync.Mutex
	var logged []struct {
		StatusCode int  `json:"status_code"`
		IsError    bool `json:"is_error"`
	}
	webhook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Logs []struct {
				StatusCode int  `json:"status_code"`
				IsError    bool `json:"is_error"`
			} `json:"logs"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		logMu.Lock()
		logged = append(logged, body.Logs...)
		logMu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	defer webhook.Close()

	cfg := config.DefaultConfig()
	cfg.Providers["openai"] = config.ProviderConfig{
		APIFormat: "openai",
		APIKey:    "sk-test",
		BaseURL:   upstream.URL + "/v1",
		Models:    []string{"gpt-5-mini"},
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	flusher := loggingplugin.NewLogFlusher(webhook.URL, "", time.Hour, 100)
	lp := loggingplugin.New(config.RequestLoggingConfig{Enabled: true}, nil)
	lp.SetFlusher(flusher)
	eng := pipeline.NewEngine(lp)
	srv := New(cfg, "", reg, eng, nil, nil, nil, nil, nil, nil, nil)

	ctx, cancel := context.WithCancel(context.Background())
	reqBody := `{"model":"gpt-5-mini","messages":[{"role":"user","content":"hello"}],"stream":false}`
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(reqBody)).WithContext(ctx)
	req.Header.Set("Content-Type", "application/json")
	rr := httptest.NewRecorder()

	done := make(chan struct{})
	go func() {
		defer close(done)
		srv.httpServer.Handler.ServeHTTP(rr, req)
	}()

	select {
	case <-upstreamStarted:
	case <-time.After(3 * time.Second):
		t.Fatal("upstream never received request")
	}
	cancel()
	<-done

	flusher.Close(context.Background())
	logMu.Lock()
	defer logMu.Unlock()
	if len(logged) != 1 {
		t.Fatalf("expected 1 logged record, got %d: %+v", len(logged), logged)
	}
	if logged[0].StatusCode != 499 || logged[0].IsError {
		t.Fatalf("non-stream cancel logged %+v, want StatusCode=499 IsError=false", logged[0])
	}
}
