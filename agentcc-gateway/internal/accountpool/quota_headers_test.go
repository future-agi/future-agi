package accountpool

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestQuotaHeaderPercentScalesAnthropicFractionOnlyAndKeepsRealWindows(t *testing.T) {
	q := NewQuotaTracker()
	a := &Account{ID: "acct"}
	q.ObserveResponse(a.ID, "", http.StatusOK, http.Header{
		"Anthropic-Ratelimit-Unified-5h-Utilization":          {"0.33"},
		"Anthropic-Ratelimit-Unified-5h-Status":               {"allowed"},
		"Anthropic-Ratelimit-Unified-7d-Utilization":          {"0.75"},
		"Anthropic-Ratelimit-Unified-7d-Status":               {"warning"},
		"Anthropic-Ratelimit-Unified-Representative-Claim":    {"five_hour"},
		"Anthropic-Ratelimit-Unified-Overage-Status":          {"rejected"},
		"X-Codex-Primary-Used-Percent":                        {"1"},
		"X-Codex-Primary-Reset-After-Seconds":                 {"420"},
		"X-Codex-Secondary-Used-Percent":                      {"22"},
		"X-Codex-Secondary-Reset-After-Seconds":               {"86400"},
		"X-Codex-Plan-Type":                                   {"plus"},
		"X-Codex-Representative-Claim":                        {"must_not_create_window"},
		"X-Codex-Overage-Status":                              {"must_not_create_window"},
		"X-Codex-5h-Status":                                   {"must_be_ignored"},
		"X-Codex-Primary-5h-Reset-After-Seconds":              {"999"},
	})
	got := q.Snapshot(a)
	byName := make(map[string]QuotaWindow, len(got.Windows))
	for _, w := range got.Windows {
		if w.Name == "representative" || w.Name == "overage" {
			t.Fatalf("fake metadata entry %q polluted Windows[]: %+v", w.Name, got.Windows)
		}
		byName[w.Name] = w
	}
	if five, ok := byName["5h"]; !ok || five.UsedPct != 33 || five.Status != "allowed" {
		t.Fatalf("anthropic 5h window = %+v (ok=%v), want used=33 status=allowed", five, ok)
	}
	if seven, ok := byName["7d"]; !ok || seven.UsedPct != 75 || seven.Status != "warning" {
		t.Fatalf("anthropic 7d window = %+v (ok=%v), want used=75 status=warning", seven, ok)
	}
	if primary, ok := byName["primary"]; !ok || primary.UsedPct != 1 || primary.ResetAfterSec != 420 || primary.ResetsAt == nil {
		t.Fatalf("codex primary window = %+v (ok=%v), want used=1 reset_after=420", primary, ok)
	}
	if secondary, ok := byName["secondary"]; !ok || secondary.UsedPct != 22 || secondary.ResetAfterSec != 86400 || secondary.ResetsAt == nil {
		t.Fatalf("codex secondary window = %+v (ok=%v), want used=22 reset_after=86400", secondary, ok)
	}
	if got.RepresentativeWindow != "five_hour" {
		t.Fatalf("RepresentativeWindow = %q, want five_hour", got.RepresentativeWindow)
	}
	if got.OverageStatus != "rejected" {
		t.Fatalf("OverageStatus = %q, want rejected", got.OverageStatus)
	}
	if got.PlanType != "plus" {
		t.Fatalf("PlanType = %q, want plus", got.PlanType)
	}
}

func TestRefreshUsagePersistsAnthropicAndCodexWindowsAndRedactsProbeError(t *testing.T) {
	var sawCodexOriginator, sawCodexUA string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/oauth/usage":
			if r.Header.Get("anthropic-beta") != AnthropicOAuthBetaHeader {
				t.Errorf("anthropic-beta = %q, want %q", r.Header.Get("anthropic-beta"), AnthropicOAuthBetaHeader)
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{
				"five_hour":{"utilization":28.5,"resets_at":"2026-12-30T10:00:00Z"},
				"seven_day":{"utilization":64.0,"resets_at":"2027-01-05T00:00:00Z"},
				"extra_usage":{"is_enabled":true}
			}`))
		case "/backend-api/wham/usage":
			sawCodexOriginator = r.Header.Get("originator")
			sawCodexUA = r.Header.Get("User-Agent")
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{
				"plan_type":"pro",
				"rate_limit":{
					"allowed":true,
					"limit_reached":false,
					"primary_window":{"used_percent":12,"limit_window_seconds":18000,"reset_after_seconds":900},
					"secondary_window":{"used_percent":45,"limit_window_seconds":604800,"reset_after_seconds":100000}
				}
			}`))
		case "/backend-api/codex/models":
			if r.URL.Query().Get("client_version") != "0.180.0" {
				t.Errorf("client_version = %q, want 0.180.0", r.URL.Query().Get("client_version"))
			}
			if r.Header.Get("originator") != codexOriginatorHeader || r.Header.Get("User-Agent") == "" {
				t.Errorf("codex models headers missing originator/UA: originator=%q ua=%q", r.Header.Get("originator"), r.Header.Get("User-Agent"))
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"models":[{"slug":"gpt-5.3-codex"}]}`))
		default:
			w.WriteHeader(http.StatusInternalServerError)
			_, _ = w.Write([]byte(`{"error":"internal secret detail sk-secret-leak"}`))
		}
	}))
	defer srv.Close()

	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	mgr.refreshClient = srv.Client()
	mgr.providerBaseOverrides = map[string]string{
		"anthropic-usage": srv.URL,
		"codex-usage":     srv.URL,
		"openai-codex":    srv.URL,
	}
	caller := Caller{WorkspaceID: "ws-usage", UserID: "alice", IsAdmin: true}

	// 1. Anthropic usage refresh persists 5h & 7d windows into QuotaTracker for subsequent GET /{id}/usage.
	anthView, err := mgr.CreateAccount(caller, CreateAccountRequest{
		Provider:         "anthropic",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OAuthAccessToken: "sk-ant-oat01-usage-test",
	})
	if err != nil {
		t.Fatalf("CreateAccount anthropic: %v", err)
	}
	anthAcct, _ := mgr.store.Get(anthView.ID)
	snap, cached, source, err := mgr.refreshUsage(context.Background(), anthAcct)
	if err != nil || cached || source != "upstream_probe" {
		t.Fatalf("anthropic refreshUsage cached=%v source=%q err=%v", cached, source, err)
	}
	if snap.OverageStatus != "enabled" || snap.UsageSource != "upstream_probe" || snap.UsageSyncedAt == nil {
		t.Fatalf("anthropic snapshot metadata = %+v", snap)
	}
	persisted, err := mgr.GetAccount(caller, anthView.ID)
	if err != nil {
		t.Fatalf("GetAccount anthropic: %v", err)
	}
	anthWindows := map[string]QuotaWindow{}
	for _, w := range persisted.Quota.Windows {
		anthWindows[w.Name] = w
	}
	if anthWindows["5h"].UsedPct != 28.5 || anthWindows["7d"].UsedPct != 64.0 {
		t.Fatalf("persisted anthropic windows = %+v, want 5h=28.5 7d=64", persisted.Quota.Windows)
	}

	// 2. Codex usage refresh sends originator + User-Agent and persists primary & secondary windows.
	codexView, err := mgr.CreateAccount(caller, CreateAccountRequest{
		Provider:         "openai-codex",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OAuthAccessToken: "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1MSJ9.sig",
	})
	if err != nil {
		t.Fatalf("CreateAccount codex: %v", err)
	}
	codexAcct, _ := mgr.store.Get(codexView.ID)
	codexSnap, _, _, err := mgr.refreshUsage(context.Background(), codexAcct)
	if err != nil {
		t.Fatalf("codex refreshUsage: %v", err)
	}
	if sawCodexOriginator != codexOriginatorHeader || !strings.Contains(sawCodexUA, "codex_cli_rs/") {
		t.Fatalf("codex usage headers originator=%q ua=%q", sawCodexOriginator, sawCodexUA)
	}
	if codexSnap.PlanType != "pro" {
		t.Fatalf("codex PlanType = %q, want pro", codexSnap.PlanType)
	}
	persistedCodex, err := mgr.GetAccount(caller, codexView.ID)
	if err != nil {
		t.Fatalf("GetAccount codex: %v", err)
	}
	codexWindows := map[string]QuotaWindow{}
	for _, w := range persistedCodex.Quota.Windows {
		codexWindows[w.Name] = w
	}
	if codexWindows["primary"].UsedPct != 12 || codexWindows["secondary"].UsedPct != 45 {
		t.Fatalf("persisted codex windows = %+v, want primary=12 secondary=45", persistedCodex.Quota.Windows)
	}

	// 3. Codex live model discovery uses client_version=0.180.0 and originator/User-Agent headers.
	models, fallback, err := mgr.fetchLiveProviderModelsWithCreds(context.Background(), codexAcct, CredentialMaterial{AccessToken: "tok"})
	if err != nil || fallback || len(models) != 1 || models[0] != "gpt-5.3-codex" {
		t.Fatalf("codex models = %v fallback=%v err=%v", models, fallback, err)
	}

	// 4. RefreshUsage HTTP endpoint redacts probe_error when upstream fails.
	mgr.providerBaseOverrides["anthropic-usage"] = "http://127.0.0.1:1"
	failView, err := mgr.CreateAccount(caller, CreateAccountRequest{
		Provider:         "anthropic",
		AuthType:         AuthTypeOAuth2,
		Scope:            ScopePersonal,
		OAuthAccessToken: "sk-ant-oat01-fail-test",
	})
	if err != nil {
		t.Fatalf("CreateAccount fail: %v", err)
	}
	h := NewHTTPHandler(mgr, func(*http.Request) (Caller, error) { return caller, nil })
	rec := httptest.NewRecorder()
	h.RefreshUsage(rec, httptest.NewRequest(http.MethodPost, "/v1/account-pools/"+failView.ID+"/usage/refresh", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("RefreshUsage status = %d, want 200; body=%s", rec.Code, rec.Body.String())
	}
	var respBody map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &respBody); err != nil {
		t.Fatalf("decode RefreshUsage: %v", err)
	}
	probeErrStr, _ := respBody["probe_error"].(string)
	if probeErrStr != "upstream usage probe failed" || strings.Contains(probeErrStr, "127.0.0.1") || strings.Contains(probeErrStr, "dial") {
		t.Fatalf("probe_error leaked raw transport error: %q", probeErrStr)
	}
}
