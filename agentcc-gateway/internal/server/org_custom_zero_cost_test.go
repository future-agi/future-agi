package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestOrgCustomZeroRateEmitsLogEntryWithoutChargingCreditsOrBudget(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"chatcmpl-zero","object":"chat.completion","created":1,"model":"gpt-4o-mini","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1000,"completion_tokens":500,"total_tokens":1500}}`)
	}))
	t.Cleanup(upstream.Close)

	type webhookLogEntry struct {
		RequestID        string            `json:"request_id"`
		Model            string            `json:"model"`
		PromptTokens     int               `json:"prompt_tokens"`
		CompletionTokens int               `json:"completion_tokens"`
		TotalTokens      int               `json:"total_tokens"`
		Cost             *float64          `json:"cost"`
		Metadata         map[string]string `json:"metadata"`
	}
	type webhookPayload struct {
		Logs []webhookLogEntry `json:"logs"`
	}

	var mu sync.Mutex
	var flushed []webhookLogEntry
	webhook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload webhookPayload
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		mu.Lock()
		flushed = append(flushed, payload.Logs...)
		mu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(webhook.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:          "org-zero-managed",
			Key:           "sk-agentcc-org-zero-managed",
			Owner:         "org-zero-user",
			KeyType:       "managed",
			CreditBalance: 10.0,
			Metadata:      map[string]string{"org_id": "org-zero"},
		},
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		Type:      "openai",
		APIFormat: "openai",
		BaseURL:   upstream.URL,
		APIKey:    "fake-key",
		Models:    []string{"gpt-4o-mini"},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	ks := auth.NewKeyStore(cfg.Auth)
	tenantStore := tenant.NewStore()
	tenantStore.Set("org-zero", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"openai": {
				Enabled: true,
				APIKey:  "org-fake-key",
				Models:  []string{"gpt-4o-mini"},
			},
		},
		Budgets: &tenant.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "monthly",
			OrgLimit:      100,
		},
		CostTracking: &tenant.CostTrackingConfig{
			Enabled: true,
			CustomPricing: map[string]*tenant.CustomPricing{
				"gpt-4o-mini": {InputPerMTok: 0, OutputPerMTok: 0},
			},
		},
	})

	db := testModelDBPtr()
	tracker := budgetpkg.NewTracker(config.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		Org:           &config.BudgetLevelConfig{Limit: 100},
	})
	budgetPricing := budgetplugin.NewPricingLookup(map[string]config.CustomPricing{
		"gpt-4o-mini": {InputPerMTok: 1.0, OutputPerMTok: 2.0},
	})

	logCfg := config.RequestLoggingConfig{
		Enabled:    true,
		BufferSize: 16,
		Workers:    1,
	}
	logPlugin := loggingplugin.New(logCfg, tenantStore)
	flusher := loggingplugin.NewLogFlusher(webhook.URL, "", time.Hour, 100)
	logPlugin.SetFlusher(flusher)

	var logBuf bytes.Buffer
	prevLogger := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logBuf, &slog.HandlerOptions{Level: slog.LevelWarn})))
	t.Cleanup(func() { slog.SetDefault(prevLogger) })

	authPlug := authplugin.New(ks, true)
	costPlug := costplugin.New(true, db.Load, tenantStore, nil)
	creditsPlug := creditsplugin.New(true, ks)
	budgetPlug := budgetplugin.New(tracker, budgetPricing, true, tenantStore)

	engine := pipeline.NewEngine(authPlug, costPlug, creditsPlug, budgetPlug, logPlugin)
	srv := New(cfg, "", registry, engine, ks, nil, nil, nil, db, tenantStore, nil)
	t.Cleanup(func() { _ = srv.Shutdown(context.Background()) })
	costPlug.SetPriceTables(srv.PriceTableName)
	srv.ready.Store(true)

	req := httptest.NewRequest(
		http.MethodPost,
		"/v1/chat/completions",
		strings.NewReader(`{"model":"gpt-4o-mini","messages":[{"role":"user","content":"hello"}]}`),
	)
	req.Header.Set("Authorization", "Bearer sk-agentcc-org-zero-managed")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200; body=%s", w.Code, w.Body.String())
	}
	if got := w.Header().Get("x-agentcc-cost"); got != "0.000000" {
		t.Fatalf("x-agentcc-cost = %q, want 0.000000", got)
	}
	if got := w.Header().Get("x-agentcc-credits-used"); got != "" {
		t.Fatalf("x-agentcc-credits-used = %q, want empty for zero custom cost", got)
	}

	keys := ks.List()
	if len(keys) != 1 {
		t.Fatalf("expected 1 key, got %d", len(keys))
	}
	if got, want := keys[0].BalanceMicros(), auth.USDToMicros(10.0); got != want {
		t.Fatalf("managed key balance = %d micros, want unchanged %d micros", got, want)
	}

	if spend, _ := tracker.GetSpend("org", ""); spend != 0 {
		t.Fatalf("global budget spend = %v, want 0", spend)
	}
	if strings.Contains(logBuf.String(), "budget: no pricing") {
		t.Fatalf("unexpected budget pricing warning: %s", logBuf.String())
	}

	// Synchronously flush buffered logs to the webhook and verify the emitted entry.
	logPlugin.Close()

	mu.Lock()
	defer mu.Unlock()
	if len(flushed) != 1 {
		t.Fatalf("flushed %d log entries, want 1", len(flushed))
	}
	entry := flushed[0]
	if entry.Model != "gpt-4o-mini" || entry.PromptTokens != 1000 || entry.CompletionTokens != 500 || entry.TotalTokens != 1500 {
		t.Fatalf("unexpected entry usage: %+v", entry)
	}
	if entry.Cost == nil || *entry.Cost != 0 {
		t.Fatalf("flushed cost = %v, want explicit 0", entry.Cost)
	}
	if got := entry.Metadata["cost"]; got != "0.000000" {
		t.Fatalf("flushed metadata[cost] = %q, want 0.000000", got)
	}
	if got := entry.Metadata["cost_source"]; got != costplugin.CostSourceOrgCustom {
		t.Fatalf("flushed metadata[cost_source] = %q, want %q", got, costplugin.CostSourceOrgCustom)
	}
	if entry.RequestID == "" {
		t.Fatalf("flushed entry missing request_id: %+v", entry)
	}
}
