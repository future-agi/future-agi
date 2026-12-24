package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// TestSpendRestoreHoldVisibleOnReadyzAndFailClosedUntilSeeded verifies
// end-to-end that while the startup spend summary has not loaded yet:
//   - /readyz remains 200 (so unbudgeted traffic stays served and replicas do
//     not all drop out together) and reports the hold under "budgets".
//   - Blocking org budgets fail closed with 503 budget_state_unavailable.
//   - Unbudgeted org requests are still admitted.
//
// Once the control plane answers the spend summary, /readyz clears "budgets"
// and blocking org budgets enforce the restored spend (429 when over limit).
func TestSpendRestoreHoldVisibleOnReadyzAndFailClosedUntilSeeded(t *testing.T) {
	var allowCP atomic.Bool
	cp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !allowCP.Load() {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		summary := tenant.SpendSummary{
			Period:      "monthly",
			PeriodStart: logspool.PeriodStart("monthly", time.Now().UTC()).Format(time.RFC3339),
			Orgs: map[string]tenant.OrgSpendSummary{
				"org-over": {TotalSpend: 15.0},
			},
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"status": true, "result": summary})
	}))
	defer cp.Close()

	store := tenant.NewStore()
	// The first org config load has been applied; /readyz waits for it.
	orgs := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, `{"status":true,"result":{}}`)
	}))
	defer orgs.Close()
	if err := tenant.SyncFromControlPlane(context.Background(), orgs.URL, "", store); err != nil {
		t.Fatal(err)
	}
	if err := store.Set("org-over", &tenant.OrgConfig{
		Budgets: &tenant.BudgetsConfig{
			Enabled:       true,
			HardLimit:     true,
			DefaultPeriod: "monthly",
			OrgLimit:      10.0,
		},
	}); err != nil {
		t.Fatal(err)
	}

	port := freePort(t)
	cfg := config.DefaultConfig()
	cfg.Server.Host = "127.0.0.1"
	cfg.Server.Port = port
	cfg.ControlPlane.URL = cp.URL
	cfg.ControlPlane.AdminToken = "synthetic-test-token"
	cfg.Budgets.DefaultPeriod = "monthly"

	budgetPlugin, tracker := buildBudgetPlugin(cfg, store, nil)
	budgetPlugin.RequireSpendSeed()

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	ks := auth.NewKeyStore(cfg.Auth)
	ks.SyncFromHashes(nil)
	srv := server.New(cfg, "", registry, pipeline.NewEngine(budgetPlugin), ks, nil, nil, nil, nil, store, nil)
	srv.SetBudgetSeedHold(budgetPlugin.SpendSeedHold)
	srv.MarkInitialSyncDone()

	startErr := make(chan error, 1)
	go func() { startErr <- srv.Start() }()
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := srv.Shutdown(ctx); err != nil {
			t.Logf("server shutdown: %v", err)
		}
	})

	readyzURL := fmt.Sprintf("http://127.0.0.1:%d/readyz", port)
	httpClient := &http.Client{Timeout: 2 * time.Second}
	checkReadyz := func() (int, map[string]any, error) {
		resp, reqErr := httpClient.Get(readyzURL)
		if reqErr != nil {
			return 0, nil, reqErr
		}
		defer resp.Body.Close()
		var body map[string]any
		if decErr := json.NewDecoder(resp.Body).Decode(&body); decErr != nil {
			return resp.StatusCode, nil, decErr
		}
		return resp.StatusCode, body, nil
	}

	// Wait for listener readiness using a bounded deadline.
	deadline := time.Now().Add(5 * time.Second)
	var code int
	var body map[string]any
	for {
		var reqErr error
		code, body, reqErr = checkReadyz()
		if reqErr == nil && code == http.StatusOK {
			break
		}
		select {
		case err := <-startErr:
			t.Fatalf("server exited early: %v", err)
		default:
		}
		if time.Now().After(deadline) {
			t.Fatalf("server did not become ready before deadline (last code=%d body=%v err=%v)", code, body, reqErr)
		}
		<-time.After(15 * time.Millisecond)
	}

	holdMsg, _ := body["budgets"].(string)
	if !strings.HasPrefix(holdMsg, "budgets held:") {
		t.Fatalf("before seed: /readyz budgets = %q, want prefix budgets held:", holdMsg)
	}

	// Blocking budget org fails closed with 503 budget_state_unavailable.
	rcHeld := models.AcquireRequestContext()
	rcHeld.Model = "gpt-4o"
	rcHeld.Metadata[tenant.MetadataKeyOrgID] = "org-over"
	resHeld := budgetPlugin.ProcessRequest(context.Background(), rcHeld)
	rcHeld.Release()
	if resHeld.Error == nil || resHeld.Error.Status != http.StatusServiceUnavailable || resHeld.Error.Code != "budget_state_unavailable" {
		t.Fatalf("before seed: budgeted org result = %+v, want 503 budget_state_unavailable", resHeld.Error)
	}

	// Unbudgeted org is still served while spend seed holds blocking budgets.
	rcFree := models.AcquireRequestContext()
	rcFree.Model = "gpt-4o"
	rcFree.Metadata[tenant.MetadataKeyOrgID] = "org-no-budget"
	resFree := budgetPlugin.ProcessRequest(context.Background(), rcFree)
	rcFree.Release()
	if resFree.Error != nil {
		t.Fatalf("before seed: unbudgeted org unexpectedly refused: %+v", resFree.Error)
	}

	// Now allow the control plane to serve the spend summary and run spendSeeder.
	allowCP.Store(true)
	seeder := newSpendSeeder(cfg, store, budgetPlugin, tracker, nil, nil, nil).stopOn(context.Background())
	seeder.run()

	code, body, err = checkReadyz()
	if err != nil {
		t.Fatalf("after seed: GET /readyz failed: %v", err)
	}
	if code != http.StatusOK {
		t.Fatalf("after seed: /readyz status = %d, want 200 (body=%v)", code, body)
	}
	if _, stillHeld := body["budgets"]; stillHeld {
		t.Fatalf("after seed: /readyz still reports budgets hold: %v", body)
	}

	// Blocking budget org now enforces the restored spend ($15 >= $10 -> 429).
	rcOver := models.AcquireRequestContext()
	rcOver.Model = "gpt-4o"
	rcOver.Metadata[tenant.MetadataKeyOrgID] = "org-over"
	resOver := budgetPlugin.ProcessRequest(context.Background(), rcOver)
	rcOver.Release()
	if resOver.Error == nil || resOver.Error.Status != http.StatusTooManyRequests {
		t.Fatalf("after seed: over-budget org result = %+v, want 429", resOver.Error)
	}
}
