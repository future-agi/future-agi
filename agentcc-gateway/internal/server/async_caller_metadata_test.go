package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/webhook"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type callerMetadataObservation struct {
	customKeys []string
	metadata   map[string]string
}

// callerMetadataObserverPlugin runs inside engine.Process right before
// GuardrailPlugin (priority 50) and captures the restored RequestContext
// custom metadata keys and metadata map.
type callerMetadataObserverPlugin struct {
	mu           sync.Mutex
	observations []callerMetadataObservation
}

func (p *callerMetadataObserverPlugin) Name() string  { return "caller_metadata_observer" }
func (p *callerMetadataObserverPlugin) Priority() int { return 45 }

func (p *callerMetadataObserverPlugin) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	keys := slices.Clone(rc.CustomMetadataKeys)
	sort.Strings(keys)
	meta := make(map[string]string, len(rc.Metadata))
	for k, v := range rc.Metadata {
		meta[k] = v
	}
	p.mu.Lock()
	p.observations = append(p.observations, callerMetadataObservation{
		customKeys: keys,
		metadata:   meta,
	})
	p.mu.Unlock()
	return pipeline.ResultContinue()
}

func (p *callerMetadataObserverPlugin) ProcessResponse(_ context.Context, _ *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func (p *callerMetadataObserverPlugin) snapshot() []callerMetadataObservation {
	p.mu.Lock()
	defer p.mu.Unlock()
	return slices.Clone(p.observations)
}

type asyncCallerMetadataHarness struct {
	srv            *Server
	gateway        *httptest.Server
	observer       *callerMetadataObserverPlugin
	mu             sync.Mutex
	webhookPayload []map[string]string
}

func (h *asyncCallerMetadataHarness) webhookMetadata() []map[string]string {
	h.mu.Lock()
	defer h.mu.Unlock()
	return slices.Clone(h.webhookPayload)
}

func newAsyncCallerMetadataHarness(t *testing.T) *asyncCallerMetadataHarness {
	t.Helper()

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"chatcmpl-async-meta","object":"chat.completion","model":"async-meta-model","choices":[{"index":0,"message":{"role":"assistant","content":"async ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":4,"completion_tokens":2,"total_tokens":6}}`)
	}))
	t.Cleanup(upstream.Close)

	h := &asyncCallerMetadataHarness{
		observer: &callerMetadataObserverPlugin{},
	}

	webhookSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload struct {
			Metadata map[string]string `json:"metadata"`
		}
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			t.Errorf("decode webhook payload: %v", err)
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		cp := make(map[string]string, len(payload.Metadata))
		for k, v := range payload.Metadata {
			cp[k] = v
		}
		h.mu.Lock()
		h.webhookPayload = append(h.webhookPayload, cp)
		h.mu.Unlock()

		w.Header().Set("Content-Type", "application/json")
		// The score is a risk score: it blocks once it exceeds the rule
		// threshold, so a passing verdict reports none.
		_, _ = io.WriteString(w, `{"pass":true,"score":0.0,"message":"ok"}`)
	}))
	t.Cleanup(webhookSrv.Close)

	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{
		"openai": {
			BaseURL:   upstream.URL,
			APIFormat: "openai",
			APIKey:    "synthetic-openai-key",
			Models:    []string{"async-meta-model"},
		},
	}
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:    "async-meta-key",
			Key:     "synthetic-async-meta-key",
			KeyType: "internal",
			Metadata: map[string]string{
				"org_id": "org-async-meta",
				"team":   "platform",
			},
		},
	}
	cfg.Guardrails = config.GuardrailsConfig{
		Enabled:        true,
		FailOpen:       false,
		DefaultTimeout: 5 * time.Second,
		Rules: []config.GuardrailRuleConfig{
			{
				Name:      "webhook-meta",
				Stage:     "pre",
				Mode:      "sync",
				Action:    "block",
				Threshold: 0.5,
				Config:    map[string]interface{}{"url": webhookSrv.URL},
			},
		},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("providers.NewRegistry: %v", err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	tenantStore := tenant.NewStore()
	guardrailReg := map[string]guardrails.Guardrail{
		"webhook-meta": webhook.NewConfigFileRule("webhook-meta", map[string]interface{}{"url": webhookSrv.URL}),
	}
	guardrailEngine := guardrails.NewEngine(cfg.Guardrails, guardrailReg)
	guardrailPlugin := guardrails.NewPlugin(guardrailEngine, guardrailReg, nil, nil, tenantStore)

	engine := pipeline.NewEngine(
		authplugin.New(keys, true),
		h.observer,
		guardrailPlugin,
	)

	srv := New(cfg, "", registry, engine, keys, guardrailEngine, nil, nil, testModelDBPtr(), tenantStore, nil)
	srv.ready.Store(true)
	t.Cleanup(func() { _ = srv.Shutdown(context.Background()) })

	gateway := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(gateway.Close)

	h.srv = srv
	h.gateway = gateway
	return h
}

func pollAsyncJobHTTP(t *testing.T, gatewayURL, apiKey, jobID string) async.JobResponse {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		req, err := http.NewRequest(http.MethodGet, gatewayURL+"/v1/async/"+jobID, nil)
		if err != nil {
			t.Fatalf("new poll request: %v", err)
		}
		req.Header.Set("Authorization", "Bearer "+apiKey)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("poll GET /v1/async/%s: %v", jobID, err)
		}
		body, readErr := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if readErr != nil {
			t.Fatalf("read poll response: %v", readErr)
		}
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET /v1/async/%s status=%d body=%s", jobID, resp.StatusCode, body)
		}
		var jobResp async.JobResponse
		if err := json.Unmarshal(body, &jobResp); err != nil {
			t.Fatalf("decode poll response %s: %v", body, err)
		}
		if jobResp.Status == async.StatusCompleted || jobResp.Status == async.StatusFailed {
			return jobResp
		}
		if time.Now().After(deadline) {
			t.Fatalf("async job %s still %q after 5s", jobID, jobResp.Status)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func TestAsyncInferenceRestoresCallerMetadataKeysForPipelineAndWebhook(t *testing.T) {
	h := newAsyncCallerMetadataHarness(t)
	apiKey := "synthetic-async-meta-key"
	payloadBody := `{"model":"async-meta-model","messages":[{"role":"user","content":"hello"}],"metadata":{"env":"prod"}}`
	headerMeta := `{"tenant":"acme","workflow":"billing","org_id":"spoofed","client_ip":"203.0.113.9"}`
	wantCallerKeys := []string{"env", "tenant", "workflow"}

	// Control: synchronous request through the same HTTP route and pipeline.
	syncReq, err := http.NewRequest(http.MethodPost, h.gateway.URL+"/v1/chat/completions", strings.NewReader(payloadBody))
	if err != nil {
		t.Fatalf("new sync request: %v", err)
	}
	syncReq.Header.Set("Content-Type", "application/json")
	syncReq.Header.Set("Authorization", "Bearer "+apiKey)
	syncReq.Header.Set("x-agentcc-metadata", headerMeta)
	syncResp, err := http.DefaultClient.Do(syncReq)
	if err != nil {
		t.Fatalf("sync POST /v1/chat/completions: %v", err)
	}
	syncBytes, _ := io.ReadAll(syncResp.Body)
	_ = syncResp.Body.Close()
	if syncResp.StatusCode != http.StatusOK {
		t.Fatalf("sync status=%d body=%s", syncResp.StatusCode, syncBytes)
	}

	// Queued async request with the same caller metadata header and body dimensions.
	asyncReq, err := http.NewRequest(http.MethodPost, h.gateway.URL+"/v1/chat/completions", bytes.NewBufferString(payloadBody))
	if err != nil {
		t.Fatalf("new async request: %v", err)
	}
	asyncReq.Header.Set("Content-Type", "application/json")
	asyncReq.Header.Set("Authorization", "Bearer "+apiKey)
	asyncReq.Header.Set("x-agentcc-async", "true")
	asyncReq.Header.Set("x-agentcc-metadata", headerMeta)
	asyncResp, err := http.DefaultClient.Do(asyncReq)
	if err != nil {
		t.Fatalf("async POST /v1/chat/completions: %v", err)
	}
	asyncBytes, _ := io.ReadAll(asyncResp.Body)
	_ = asyncResp.Body.Close()
	if asyncResp.StatusCode != http.StatusAccepted {
		t.Fatalf("async submit status=%d body=%s", asyncResp.StatusCode, asyncBytes)
	}

	var submitted struct {
		JobID string `json:"job_id"`
	}
	if err := json.Unmarshal(asyncBytes, &submitted); err != nil || submitted.JobID == "" {
		t.Fatalf("decode async submit response %s: %v", asyncBytes, err)
	}

	// Poll the real async status endpoint until the worker completes the job.
	completed := pollAsyncJobHTTP(t, h.gateway.URL, apiKey, submitted.JobID)
	if completed.Status != async.StatusCompleted {
		t.Fatalf("async job status=%q error=%+v", completed.Status, completed.Error)
	}
	if !strings.Contains(string(completed.Response), "async ok") {
		t.Fatalf("async job response=%s, want upstream content", completed.Response)
	}

	// Stored job carries only the caller's metadata keys (never server-owned keys).
	stored := h.srv.handlers.asyncStore.Get(submitted.JobID)
	if stored == nil {
		t.Fatalf("stored job %s missing", submitted.JobID)
	}
	storedKeys := slices.Clone(stored.CallerMetadataKeys)
	sort.Strings(storedKeys)
	if !slices.Equal(storedKeys, wantCallerKeys) {
		t.Fatalf("stored CallerMetadataKeys = %v, want %v", storedKeys, wantCallerKeys)
	}

	// Pipeline observation inside engine.Process matches sync and restores CustomMetadataKeys.
	observations := h.observer.snapshot()
	if len(observations) != 2 {
		t.Fatalf("pipeline observations = %d, want 2 (sync + async)", len(observations))
	}
	if !slices.Equal(observations[0].customKeys, wantCallerKeys) {
		t.Fatalf("sync rc.CustomMetadataKeys = %v, want %v", observations[0].customKeys, wantCallerKeys)
	}
	if !slices.Equal(observations[1].customKeys, wantCallerKeys) {
		t.Fatalf("async rc.CustomMetadataKeys = %v, want %v", observations[1].customKeys, wantCallerKeys)
	}
	if observations[1].metadata["org_id"] != "org-async-meta" ||
		observations[1].metadata["key_org_id"] != "org-async-meta" ||
		observations[1].metadata["key_team"] != "platform" {
		t.Fatalf("async rc.Metadata missing server-owned auth keys: %v", observations[1].metadata)
	}
	if observations[1].metadata["client_ip"] == "" || observations[1].metadata["client_ip"] == "203.0.113.9" {
		t.Fatalf("async rc.Metadata client_ip = %q, want non-spoofed client IP", observations[1].metadata["client_ip"])
	}
	for _, k := range []string{"org_id", "client_ip", "timeout_ms", "key_team", "auth_key_id"} {
		if slices.Contains(observations[1].customKeys, k) {
			t.Errorf("server-owned metadata key %q unexpectedly in async CustomMetadataKeys: %v", k, observations[1].customKeys)
		}
	}

	// Real webhook guardrail received caller metadata dimensions on both sync and async runs.
	webhooks := h.webhookMetadata()
	if len(webhooks) != 2 {
		t.Fatalf("webhook calls = %d, want 2 (sync + async)", len(webhooks))
	}
	for idx, label := range []string{"sync", "async"} {
		meta := webhooks[idx]
		if meta["tenant"] != "acme" || meta["workflow"] != "billing" || meta["env"] != "prod" {
			t.Errorf("%s webhook metadata = %v, want tenant=acme workflow=billing env=prod", label, meta)
		}
	}
}

func TestAsyncInferenceWithoutCallerMetadataKeepsCustomKeysEmpty(t *testing.T) {
	h := newAsyncCallerMetadataHarness(t)
	apiKey := "synthetic-async-meta-key"
	payloadBody := `{"model":"async-meta-model","messages":[{"role":"user","content":"plain"}]}`

	req, err := http.NewRequest(http.MethodPost, h.gateway.URL+"/v1/chat/completions", strings.NewReader(payloadBody))
	if err != nil {
		t.Fatalf("new async request: %v", err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+apiKey)
	req.Header.Set("x-agentcc-async", "true")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("async POST /v1/chat/completions: %v", err)
	}
	body, _ := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusAccepted {
		t.Fatalf("async submit status=%d body=%s", resp.StatusCode, body)
	}

	var submitted struct {
		JobID string `json:"job_id"`
	}
	if err := json.Unmarshal(body, &submitted); err != nil || submitted.JobID == "" {
		t.Fatalf("decode submit response %s: %v", body, err)
	}

	completed := pollAsyncJobHTTP(t, h.gateway.URL, apiKey, submitted.JobID)
	if completed.Status != async.StatusCompleted {
		t.Fatalf("async job status=%q error=%+v", completed.Status, completed.Error)
	}

	stored := h.srv.handlers.asyncStore.Get(submitted.JobID)
	if stored == nil {
		t.Fatalf("stored job %s missing", submitted.JobID)
	}
	if len(stored.CallerMetadataKeys) != 0 {
		t.Fatalf("stored CallerMetadataKeys = %v, want empty", stored.CallerMetadataKeys)
	}

	observations := h.observer.snapshot()
	if len(observations) != 1 {
		t.Fatalf("pipeline observations = %d, want 1", len(observations))
	}
	if len(observations[0].customKeys) != 0 {
		t.Fatalf("async rc.CustomMetadataKeys = %v, want empty", observations[0].customKeys)
	}
}
