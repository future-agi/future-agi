package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A call that waits is logged twice under one request ID: when it ends, without a cost,
// and when it is settled, with what the credits charge. Only the first entry has the
// call's status and error.
func TestLateCostIsLogged(t *testing.T) {
	broken := func(http.ResponseWriter, *http.Request, string) {
		time.Sleep(100 * time.Millisecond) // the text arrives first
		panic(http.ErrAbortHandler)
	}
	for name, tc := range map[string]struct {
		broken bool
		told   float64
		mode   string // the gateway's default log storage
		source string
	}{
		"stopped by its caller":  {false, 0.002, "", "provider_reported"},
		"broken off":             {true, 0.002, "", "provider_reported"},
		"no cost comes":          {false, 0, "", "catalog_max"},
		"the log storage is off": {false, 0.002, "off", "provider_reported"},
	} {
		for _, surface := range managedSurfaces {
			t.Run(name+surface, func(t *testing.T) {
				org := managedOptIn()
				before := privacy.DefaultGatewayLogStorageMode()
				privacy.SetDefaultGatewayLogStorageMode(tc.mode)
				t.Cleanup(func() { privacy.SetDefaultGatewayLogStorageMode(before) })
				logging, logged := requestLog(t)
				g := newManagedTestGatewayWith(t, org, managedGatewayOptions{extraPlugins: []pipeline.Plugin{logging}, authPlugin: true})
				l := waitForCosts(t, g, "memory")
				g.ledger.SetMicros("org-m", auth.USDToMicros(5))
				l.told["gen-1"] = tc.told

				headers := map[string]string{"X-AgentCC-Metadata": `{"cost_pending":"true","settles_pending":"true","settles_request":"true","team":"blue"}`}
				if tc.broken {
					up := lateCostUpstream("gen-1", "gen-1", broken)
					g.managed.streamWith.Store(&up)
					g.send(surface, fmt.Sprintf(`{"model":%q,"stream":true,"max_tokens":32000,"messages":[{"role":"user","content":"hi"}]}`, limitModel), headers)
				} else {
					stopStreamWith(g, surface, limitModel, 32_000, "gen-1", "gen-1", headers)
				}
				for range 5 {
					l.after(20 * time.Second)
				}
				charged := l.account(t, "org-m").SpentMicros

				entries := logged()
				if len(entries) != 2 || charged <= 0 {
					t.Fatalf("%d entries for a charge of %d: %v", len(entries), charged, entries)
				}
				first, late := entries[0], entries[1]
				meta := func(e map[string]any) map[string]any { m, _ := e["metadata"].(map[string]any); return m }

				if first["cost_pending"] != true || first["settles_request"] != nil || first["settles_pending"] != nil {
					t.Errorf("the marks of the first entry: %v", first)
				}
				for _, k := range []string{"cost", "prompt_tokens", "completion_tokens", "total_tokens"} {
					if first[k] != 0.0 {
						t.Errorf("the first entry has %s %v", k, first[k])
					}
				}
				for _, k := range []string{"cost_upstream", "cost_markup", "cost_landed", "usage_estimated"} {
					if first[k] != nil {
						t.Errorf("the first entry has %s %v", k, first[k])
					}
				}
				for _, k := range []string{"cost", "cost_base", "cost_markup_percent", "usage_estimated"} {
					if v := meta(first)[k]; v != nil {
						t.Errorf("the first entry's metadata has %s %v", k, v)
					}
				}
				if first["cost_source"] != "unpriced" || meta(first)["cost_source"] != "unpriced" {
					t.Errorf("the first entry's cost source: %v and %v", first["cost_source"], meta(first)["cost_source"])
				}
				attempts, _ := json.Marshal(first["attempts"])
				if first["attempts"] == nil || strings.Contains(string(attempts), "cost_micros") || strings.Contains(string(attempts), "cost_source") {
					t.Errorf("the first entry's attempts: %s", attempts)
				}
				if first["is_error"] != tc.broken || (first["status_code"] == 499.0) == tc.broken {
					t.Errorf("the first entry's status %v, error %v", first["status_code"], first["is_error"])
				}

				if late["settles_request"] != true || late["settles_pending"] != true || late["cost_pending"] != nil {
					t.Errorf("the marks of the late entry: %v", late)
				}
				usd := billing.MicrosToUSD(charged)
				if late["cost"] != usd || late["cost_source"] != tc.source || meta(late)["cost"] != fmt.Sprintf("%.6f", usd) ||
					meta(late)["cost_base"] == nil || meta(late)["cost_markup_percent"] != "5" || meta(late)["cost_source"] != tc.source {
					t.Errorf("the late entry's cost, want %v from %s: %v", usd, tc.source, late)
				}
				tokens := func(e map[string]any) (n [3]float64) {
					for i, k := range []string{"prompt_tokens", "completion_tokens", "total_tokens"} {
						n[i], _ = e[k].(float64)
					}
					return n
				}
				if n := tokens(late); n[0] <= 0 || n[1] <= 0 || n[2] != n[0]+n[1] || late["usage_estimated"] != true || meta(late)["usage_estimated"] != "true" {
					t.Errorf("the late entry has %v tokens, estimated %v and %v", n, late["usage_estimated"], meta(late)["usage_estimated"])
				}
				if late["status_code"] != 200.0 || late["is_error"] != false || late["error_message"] != nil || late["error_code"] != nil || late["latency_ms"] != 0.0 {
					t.Errorf("the late entry has a status or error of its own: %v", late)
				}
				for _, k := range []string{"request_id", "timestamp", "model", "resolved_model", "provider", "auth_key_id", "served_upstream_provider", "user_id"} {
					if k != "resolved_model" && late[k] != first[k] || late[k] == "" {
						t.Errorf("%s is %v, in the first entry %v", k, late[k], first[k])
					}
				}
				if late["resolved_model"] == nil || meta(late)["team"] != nil {
					t.Errorf("the late entry has the model %v and the caller's metadata %v", late["resolved_model"], meta(late))
				}
				// Messages does not mark its entries; the late one says what the first one does.
				off := meta(late)["gateway_log_storage_mode"]
				if off != meta(first)["gateway_log_storage_mode"] || surface == managedSurfaces[0] && (off == "off") != (tc.mode == "off") {
					t.Errorf("log storage in the late entry: %v, want %q and the first entry's", off, tc.mode)
				}
			})
		}
	}
}

// requestLog is the request log of a gateway, and what it sent once it is closed.
func requestLog(t *testing.T) (*loggingplugin.Plugin, func() []map[string]any) {
	t.Helper()
	sink := startCapcoreLogSink(t)
	flusher := loggingplugin.NewLogFlusher(sink.URL, "", time.Hour, 100)
	logging := loggingplugin.New(config.RequestLoggingConfig{Enabled: true}, tenant.NewStore())
	logging.SetFlusher(flusher)
	t.Cleanup(logging.Close)
	return logging, func() []map[string]any {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		flusher.Close(ctx)
		sink.mu.Lock()
		defer sink.mu.Unlock()
		return sink.entries
	}
}

// Another gateway logs the cost with the model that answered, which may not be the one
// that was asked for, and with the tokens that the first gateway estimated. A payer that
// cannot be read is an error, and nothing is logged.
func TestAnotherGatewayLogsALateCost(t *testing.T) {
	logging, logged := requestLog(t)
	h := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{extraPlugins: []pipeline.Plugin{logging}}).srv.handlers
	first := newManagedTestGateway(t, managedOptIn()).srv.handlers
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.RequestID, rc.Model, rc.ResolvedModel = "req-1", "asked", "answered"
	rc.ProviderUsage = &models.Usage{PromptTokens: 10, CompletionTokens: 4, TotalTokens: 14, Estimated: true,
		PromptDetails: models.PromptTokensDetails{CachedTokens: 6, CacheWriteTokens: 3}, CompletionDetails: models.CompletionTokensDetails{ReasoningTokens: 2}}
	payer, err := first.LateCostPayer(rc)
	if err != nil {
		t.Fatal(err)
	}
	if err := h.LogLateCost(context.Background(), finalcost.Record{Payer: json.RawMessage(`"x"`)}, billing.Settlement{}); err == nil {
		t.Error("no error for a payer that cannot be read")
	}
	if err := h.LogLateCost(context.Background(), finalcost.Record{Payer: payer}, billing.Settlement{}); err != nil {
		t.Fatal(err)
	}
	entries := logged()
	if len(entries) != 1 {
		t.Fatalf("logged %v", entries)
	}
	for k, want := range map[string]any{"model": "asked", "resolved_model": "answered", "prompt_tokens": 10.0, "completion_tokens": 4.0, "total_tokens": 14.0,
		"cached_tokens": 6.0, "cache_write_tokens": 3.0, "reasoning_tokens": 2.0, "usage_estimated": true, "cost": 0.0, "cost_source": "provider_reported"} {
		if entries[0][k] != want {
			t.Errorf("%s is %v, want %v", k, entries[0][k], want)
		}
	}
	if meta, _ := entries[0]["metadata"].(map[string]any); meta["cost_source"] != "provider_reported" || meta["cost"] != "0.000000" {
		t.Errorf("a call that costs nothing: %v", meta)
	}
}
