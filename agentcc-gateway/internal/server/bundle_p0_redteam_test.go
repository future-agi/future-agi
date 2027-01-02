package server

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	otelplugin "github.com/futureagi/agentcc-gateway/internal/plugins/otel"
	"github.com/futureagi/agentcc-gateway/internal/plugins/spendguard"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/tokenizer"
)

// mockOSSResponsesProvider implements Provider + ResponsesProvider (matching
// real OpenAI-compatible OSS providers like parasail/deepinfra/nebius, which
// handle /v1/messages via canonical chat translation and /v1/responses natively).
type mockOSSResponsesProvider struct {
	mockBundleProvider
	respHits     atomic.Int64
	lastRespBody []byte
	respFn       func(ctx context.Context, body []byte) ([]byte, int, error)
}

func (m *mockOSSResponsesProvider) CreateResponse(ctx context.Context, reqBody []byte) ([]byte, int, error) {
	m.respHits.Add(1)
	m.lastReqMu.Lock()
	m.lastRespBody = append([]byte(nil), reqBody...)
	m.lastReqMu.Unlock()
	if m.respFn != nil {
		return m.respFn(ctx, reqBody)
	}
	var parsed struct {
		Model string `json:"model"`
	}
	_ = json.Unmarshal(reqBody, &parsed)
	out := fmt.Sprintf(`{"id":"resp_test_1","object":"response","status":"completed","model":%q,"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":1000,"output_tokens":500,"total_tokens":1500}}`, parsed.Model)
	return []byte(out), http.StatusOK, nil
}

func (m *mockOSSResponsesProvider) StreamResponse(ctx context.Context, reqBody []byte) (io.ReadCloser, int, error) {
	return io.NopCloser(strings.NewReader("")), http.StatusOK, nil
}

// mockAnthropicHarnessProvider implements Provider + AnthropicNativeProvider
// for native /v1/messages tests.
type mockAnthropicHarnessProvider struct {
	mockBundleProvider
	anthHits     atomic.Int64
	lastAnthBody []byte
	anthFn       func(ctx context.Context, body []byte, headers map[string]string) ([]byte, int, error)
}

var _ providers.AnthropicNativeProvider = (*mockAnthropicHarnessProvider)(nil)

func (m *mockAnthropicHarnessProvider) CreateAnthropicMessage(ctx context.Context, reqBody []byte, headers map[string]string) ([]byte, int, http.Header, error) {
	m.anthHits.Add(1)
	m.lastReqMu.Lock()
	m.lastAnthBody = append([]byte(nil), reqBody...)
	m.lastReqMu.Unlock()
	if m.anthFn != nil {
		b, code, err := m.anthFn(ctx, reqBody, headers)
		return b, code, nil, err
	}
	var parsed struct {
		Model string `json:"model"`
	}
	_ = json.Unmarshal(reqBody, &parsed)
	out := fmt.Sprintf(`{"id":"msg_test_1","type":"message","role":"assistant","model":%q,"content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":1000,"output_tokens":500}}`, parsed.Model)
	return []byte(out), http.StatusOK, nil, nil
}

func (m *mockAnthropicHarnessProvider) CountAnthropicTokens(ctx context.Context, reqBody []byte, headers map[string]string) ([]byte, int, http.Header, error) {
	return []byte(`{"input_tokens":10}`), http.StatusOK, nil, nil
}

func (m *mockAnthropicHarnessProvider) StreamAnthropicMessage(ctx context.Context, reqBody []byte, headers map[string]string) (io.ReadCloser, int, error) {
	return io.NopCloser(strings.NewReader("")), http.StatusOK, nil
}

func signTestTUIJWT(t *testing.T, secret string, payload map[string]any) string {
	t.Helper()
	hdr := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"HS256","typ":"JWT"}`))
	rawPayload, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	body := base64.RawURLEncoding.EncodeToString(rawPayload)
	mac := hmac.New(sha256.New, []byte(secret))
	_, _ = mac.Write([]byte(hdr + "." + body))
	sig := base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
	return hdr + "." + body + "." + sig
}

// 1. P0 Red-Team: Privilege escalation on key create & update MUST be blocked,
// while control-plane sync (POST /-/keys/sync) continues accepting bundle_*.
func TestP0RedTeam_KeyCreateAndUpdatePrivilegeEscalationBlocked(t *testing.T) {
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true})
	kh := NewKeyHandlers(ks, "admin-secret-p0")

	// A. POST /-/keys with bundle_tier / bundle_promo / billing_mode / arbitrary bundle_* MUST return 400 reserved_metadata.
	attackPayloads := []struct {
		name string
		meta map[string]string
	}{
		{"bundle_tier_c", map[string]string{"org_id": "org-atk", "user_id": "u-atk", "bundle_tier": "tier_c"}},
		{"bundle_promo_true", map[string]string{"org_id": "org-atk", "user_id": "u-atk", "bundle_promo": "true"}},
		{"billing_mode_escalation", map[string]string{"org_id": "org-atk", "user_id": "u-atk", "billing_mode": "bundle_then_wallet"}},
		{"bundle_promo_expires_at", map[string]string{"org_id": "org-atk", "user_id": "u-atk", "bundle_promo_expires_at": "2099-01-01T00:00:00Z"}},
		{"bundle_seat_user_id", map[string]string{"org_id": "org-atk", "user_id": "u-atk", "bundle_seat_user_id": "victim-seat"}},
		{"bundle_prefix_custom", map[string]string{"org_id": "org-atk", "user_id": "u-atk", "bundle_custom_override": "1"}},
	}

	for _, tc := range attackPayloads {
		t.Run("create_"+tc.name, func(t *testing.T) {
			raw, _ := json.Marshal(map[string]any{
				"name":     "attacker-" + tc.name,
				"metadata": tc.meta,
			})
			req := httptest.NewRequest(http.MethodPost, "/-/keys", bytes.NewReader(raw))
			req.Header.Set("Authorization", "Bearer admin-secret-p0")
			req.Header.Set("Content-Type", "application/json")
			rec := httptest.NewRecorder()
			kh.CreateKey(rec, req)
			if rec.Code != http.StatusBadRequest {
				t.Fatalf("POST /-/keys with %v: status=%d want 400; body=%s", tc.meta, rec.Code, rec.Body.String())
			}
			if !strings.Contains(rec.Body.String(), "reserved_metadata") {
				t.Fatalf("expected reserved_metadata error, got: %s", rec.Body.String())
			}
		})
	}
	if got := len(ks.List()); got != 0 {
		t.Fatalf("expected 0 keys created after blocked escalation attempts, got %d", got)
	}

	// B. Defense-in-depth: direct KeyStore.Create with bundle_tier or billing_mode MUST return (nil, "").
	if k, raw := ks.Create("direct-bypass", "u-1", nil, nil, map[string]string{
		"org_id": "org-atk", "user_id": "u-atk", "bundle_tier": "tier_c",
	}, "off"); k != nil || raw != "" {
		t.Fatalf("direct KeyStore.Create with bundle_tier succeeded unexpectedly: %+v", k)
	}
	if k, raw := ks.Create("direct-bypass-bm", "u-1", nil, nil, map[string]string{
		"org_id": "org-atk", "user_id": "u-atk", "billing_mode": "bundle_then_wallet",
	}, "off"); k != nil || raw != "" {
		t.Fatalf("direct KeyStore.Create with billing_mode succeeded unexpectedly: %+v", k)
	}

	// C. Create a legitimate normal key, then verify PUT /-/keys/{id} blocks attaching bundle_tier or billing_mode (409).
	legitBody := `{"name":"legit-key","metadata":{"org_id":"org-legit","user_id":"u-legit"}}`
	createReq := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(legitBody))
	createReq.Header.Set("Authorization", "Bearer admin-secret-p0")
	createRec := httptest.NewRecorder()
	kh.CreateKey(createRec, createReq)
	if createRec.Code != http.StatusCreated {
		t.Fatalf("legit key create failed: %d %s", createRec.Code, createRec.Body.String())
	}
	var created struct {
		ID string `json:"id"`
	}
	_ = json.Unmarshal(createRec.Body.Bytes(), &created)

	for _, meta := range []map[string]string{
		{"org_id": "org-legit", "user_id": "u-legit", "bundle_tier": "tier_c"},
		{"org_id": "org-legit", "user_id": "u-legit", "billing_mode": "bundle_only"},
		{"org_id": "org-legit", "user_id": "u-legit", "bundle_eval_flex": "true"},
	} {
		updBody, _ := json.Marshal(map[string]any{"metadata": meta})
		updReq := httptest.NewRequest(http.MethodPut, "/-/keys/"+created.ID+"?key_id="+created.ID, bytes.NewReader(updBody))
		updReq.Header.Set("Authorization", "Bearer admin-secret-p0")
		updRec := httptest.NewRecorder()
		kh.UpdateKey(updRec, updReq)
		if updRec.Code != http.StatusConflict || !strings.Contains(updRec.Body.String(), "reserved_metadata") {
			t.Fatalf("PUT /-/keys/%s with %v: status=%d want 409 reserved_metadata; body=%s", created.ID, meta, updRec.Code, updRec.Body.String())
		}
	}

	// D. Control-plane sync (POST /-/keys/sync) MUST STILL accept bundle_* + billing_mode metadata!
	sum := sha256.Sum256([]byte("sk-agentcc-synced-seat-key-1"))
	syncPayload, _ := json.Marshal(map[string]any{
		"keys": []map[string]any{
			{
				"id":         "synced-seat-1",
				"key_hash":   hex.EncodeToString(sum[:]),
				"key_prefix": "sk-agentcc-",
				"name":       "synced-pro-seat",
				"metadata": map[string]string{
					"org_id":                  "org-cp",
					"user_id":                 "u-cp",
					"bundle_seat_user_id":     "u-cp",
					"bundle_tier":             "tier_b",
					"bundle_promo":            "true",
					"bundle_promo_expires_at": "2028-06-15T00:00:00Z",
					"billing_mode":            "bundle_then_wallet",
				},
			},
		},
	})
	syncReq := httptest.NewRequest(http.MethodPost, "/-/keys/sync", bytes.NewReader(syncPayload))
	syncReq.Header.Set("Authorization", "Bearer admin-secret-p0")
	syncRec := httptest.NewRecorder()
	kh.ImportKeys(syncRec, syncReq)
	if syncRec.Code != http.StatusOK {
		t.Fatalf("POST /-/keys/sync failed: %d %s", syncRec.Code, syncRec.Body.String())
	}
	synced := ks.Authenticate("sk-agentcc-synced-seat-key-1")
	if synced == nil {
		t.Fatal("synced key was not loaded into KeyStore")
	}
	md := ks.MetadataOf(synced)
	if md["bundle_tier"] != "tier_b" || md["billing_mode"] != "bundle_then_wallet" {
		t.Fatalf("synced bundle metadata not preserved: %+v", md)
	}
}

// 2. P0 Red-Team: ONE normalized shared weighted pool per seat (sum <= 100%,
// never summed across models!) + clean monthly reset (2028-03:promo -> 2028-04:paid).
func TestP0RedTeam_SharedWeightedPoolSumCapAndMonthlyReset(t *testing.T) {
	rh := newRedteamHarness(t, false)
	cur := time.Date(2028, 3, 5, 12, 0, 0, 0, time.UTC)
	rh.mr.SetTime(cur)
	rh.quotaStore = redisstate.NewBundleQuotaStore(rh.redisClient, "", redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	})
	rh.handlers.SetBundleQuotaStore(rh.quotaStore)

	// Return exact large token usage to consume 50% of synthetic test allowance per request:
	// - glm-5.3 (200 USD synthetic cap, 4.40 USD/M completion): 22,727,273 completion tokens = 50% of pool
	// - kimi-k3.1-pro (100 USD synthetic cap, 10.00 USD/M completion): 5,000,000 completion tokens = 50% of pool
	rh.ossProv.chatFn = func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		ct := 100
		switch req.Model {
		case "glm-5.3":
			ct = 22_727_273
		case "kimi-k3.1-pro":
			ct = 5_000_000
		}
		return &models.ChatCompletionResponse{
			ID:      "chatcmpl-pool",
			Object:  "chat.completion",
			Created: cur.Unix(),
			Model:   req.Model,
			Choices: []models.Choice{{Index: 0, Message: models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)}, FinishReason: "stop"}},
			Usage:   &models.Usage{PromptTokens: 0, CompletionTokens: ct, TotalTokens: ct},
		}, nil
	}

	isPromo := false
	interactive := false
	authMethod := "static_api_key"
	surface := "api"
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:     "org-pool:seat-1",
			OrgID:       "org-pool",
			UserID:      "seat-1",
			Tier:        testTierB,
			IsPromo:     isPromo,
			AuthMethod:  authMethod,
			Surface:     surface,
			Interactive: interactive,
			ClientIP:    "73.162.10.5",
		}, true
	})

	// Week 1: burn 50% of shared pool on glm-5.3.
	rec1 := rh.postChat(`{"model":"glm-5.3","max_tokens":500,"messages":[{"role":"user","content":"w1"}]}`, nil)
	if rec1.Code != http.StatusOK {
		t.Fatalf("week1 glm-5.3 failed: %d %s", rec1.Code, rec1.Body.String())
	}

	// Week 2: burn 50% of shared pool on kimi-k3.1-pro -> total shared pool = 100%!
	cur = cur.Add(7 * 24 * time.Hour)
	rh.mr.SetTime(cur)
	rec2 := rh.postChat(`{"model":"kimi-k3.1-pro","max_tokens":500,"messages":[{"role":"user","content":"w2"}]}`, nil)
	if rec2.Code != http.StatusOK {
		t.Fatalf("week2 kimi-k3.1-pro failed: %d %s", rec2.Code, rec2.Body.String())
	}

	// Week 3 (same month): calling a THIRD untouched model (glm-5.4) via non-interactive static key
	// MUST be rejected with 429 monthly_cap_exhausted (proving sum <= 100% across models).
	cur = cur.Add(7 * 24 * time.Hour)
	rh.mr.SetTime(cur)
	rec3 := rh.postChat(`{"model":"glm-5.4","max_tokens":500,"messages":[{"role":"user","content":"w3"}]}`, nil)
	if rec3.Code != http.StatusTooManyRequests || !strings.Contains(rec3.Body.String(), "monthly_cap_exhausted") {
		t.Fatalf("third model after 50%% GLM-5.3 + 50%% Kimi MUST fail 429 monthly_cap_exhausted (shared pool), got %d: %s", rec3.Code, rec3.Body.String())
	}

	// And interactive TUI on paid tier_b gracefully falls back to slow-lane flash instead of billing glm-5.4!
	interactive = true
	authMethod = "tui_jwt"
	surface = "omega_tui"
	rec3Slow := rh.postChat(`{"model":"glm-5.4","max_tokens":500,"messages":[{"role":"user","content":"w3-tui"}]}`, nil)
	if rec3Slow.Code != http.StatusOK || rec3Slow.Header().Get("X-Omega-Bundle-Funding") != redisstate.FundingSlowLaneFallback {
		t.Fatalf("interactive TUI after 100%% shared pool should enter slow lane, got %d funding=%q body=%s",
			rec3Slow.Code, rec3Slow.Header().Get("X-Omega-Bundle-Funding"), rec3Slow.Body.String())
	}

	// Now verify promo exhaustion (2028-03:promo) NEVER blocks next-month paid subscription (2028-04:paid)!
	rh.mr.HSet("bundle:{org-pool:seat-reset}:state", "spent:pool:oss:2028-03:promo", "1000000000")
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:        "org-pool:seat-reset",
			OrgID:          "org-pool",
			UserID:         "seat-reset",
			Tier:           testTierB,
			IsPromo:        isPromo,
			PromoExpiresAt: "2028-03-16T00:00:00Z",
			AuthMethod:     "tui_jwt",
			Surface:        "omega_tui",
			Interactive:    true,
			ClientIP:       "73.162.10.5",
		}, true
	})

	// Still in promo epoch: blocked 429 monthly_cap_exhausted.
	cur = time.Date(2028, 3, 10, 12, 0, 0, 0, time.UTC)
	rh.mr.SetTime(cur)
	isPromo = true
	recPromo := rh.postChat(`{"model":"glm-5.3","max_tokens":500,"messages":[{"role":"user","content":"promo"}]}`, nil)
	if recPromo.Code != http.StatusTooManyRequests || !strings.Contains(recPromo.Body.String(), "monthly_cap_exhausted") {
		t.Fatalf("promo at 100%% should fail 429 monthly_cap_exhausted, got %d: %s", recPromo.Code, recPromo.Body.String())
	}

	// Advance to next-month paid subscription (2028-04:paid): MUST succeed 200 OK cleanly!
	cur = time.Date(2028, 4, 1, 0, 1, 0, 0, time.UTC)
	rh.mr.SetTime(cur)
	isPromo = false
	recNextPaid := rh.postChat(`{"model":"glm-5.3","max_tokens":500,"messages":[{"role":"user","content":"paid"}]}`, nil)
	if recNextPaid.Code != http.StatusOK {
		t.Fatalf("next-month paid subscription after promo exhaustion MUST succeed 200 OK, got %d: %s", recNextPaid.Code, recNextPaid.Body.String())
	}
}

// 3. P0 Red-Team: promo_expires_at enforced atomically inside Lua via Redis TIME
// + strict per-seat keying (org_id:user_id failing closed when user_id is missing).
func TestP0RedTeam_PromoExpiresAtViaRedisTimeAndPerSeatIsolation(t *testing.T) {
	rh := newRedteamHarness(t, false)
	rh.handlers.SetBundlePromoExpiresAt("2028-03-16T00:00:00Z")

	// A. Before promo_expires_at (Redis TIME = 2028-03-15T23:59:00Z): 200 OK.
	cur := time.Date(2028, 3, 15, 23, 59, 0, 0, time.UTC)
	rh.mr.SetTime(cur)
	rh.quotaStore = redisstate.NewBundleQuotaStore(rh.redisClient, "", redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	})
	rh.handlers.SetBundleQuotaStore(rh.quotaStore)
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:     "org-promo:u-1",
			OrgID:       "org-promo",
			UserID:      "u-1",
			Tier:        testTierB,
			IsPromo:     true,
			AuthMethod:  "tui_jwt",
			Surface:     "omega_tui",
			Interactive: true,
			ClientIP:    "73.162.10.5",
		}, true
	})
	recBefore := rh.postChat(`{"model":"glm-5.3","max_tokens":256,"messages":[{"role":"user","content":"before"}]}`, nil)
	if recBefore.Code != http.StatusOK {
		t.Fatalf("promo before expiry failed: %d %s", recBefore.Code, recBefore.Body.String())
	}

	// B. Advance Redis TIME past promo_expires_at (2028-03-16T00:00:01Z): MUST fail 403 promo_expired!
	cur = time.Date(2028, 3, 16, 0, 0, 1, 0, time.UTC)
	rh.mr.SetTime(cur)
	hitsBefore := rh.ossProv.hits.Load()
	recAfter := rh.postChat(`{"model":"glm-5.3","max_tokens":256,"messages":[{"role":"user","content":"after"}]}`, nil)
	if recAfter.Code != http.StatusForbidden || !strings.Contains(recAfter.Body.String(), "promo_expired") {
		t.Fatalf("promo after Redis TIME expiry MUST fail 403 promo_expired, got %d: %s", recAfter.Code, recAfter.Body.String())
	}
	if rh.ossProv.hits.Load() != hitsBefore {
		t.Fatal("upstream provider was called after promo_expires_at elapsed")
	}

	// C. Missing user_id on per-seat bundle MUST fail closed 403 bundle_seat_required.
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			OrgID:      "org-missing-seat",
			UserID:     "", // missing!
			Tier:       testTierA,
			AuthMethod: "static_api_key",
		}, true
	})
	recNoSeat := rh.postChat(`{"model":"glm-5.3","max_tokens":256,"messages":[{"role":"user","content":"noseat"}]}`, nil)
	if recNoSeat.Code != http.StatusForbidden || !strings.Contains(recNoSeat.Body.String(), "bundle_seat_required") {
		t.Fatalf("missing user_id MUST fail closed 403 bundle_seat_required, got %d: %s", recNoSeat.Code, recNoSeat.Body.String())
	}

	// D. Two users in the same org get completely isolated per-seat pools.
	rh.mr.HSet("bundle:{org-shared:seat-a}:state", "spent:pool:oss:2028-03:paid", "1000000000")
	curUser := "seat-a"
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			OrgID:      "org-shared",
			UserID:     curUser,
			Tier:       testTierA,
			AuthMethod: "static_api_key",
		}, true
	})
	recA := rh.postChat(`{"model":"glm-5.3","max_tokens":256,"messages":[{"role":"user","content":"a"}]}`, nil)
	if recA.Code != http.StatusTooManyRequests {
		t.Fatalf("exhausted seat-a should fail 429, got %d: %s", recA.Code, recA.Body.String())
	}
	curUser = "seat-b"
	recB := rh.postChat(`{"model":"glm-5.3","max_tokens":256,"messages":[{"role":"user","content":"b"}]}`, nil)
	if recB.Code != http.StatusOK {
		t.Fatalf("fresh seat-b in same org MUST succeed 200 OK, got %d: %s", recB.Code, recB.Body.String())
	}
}

// 4. P0 Red-Team: Multimodal rejection on tier_free & promo tier_b, bounded
// conservative media hold on paid tiers, AND cache_write + reasoning_tokens
// exact Dec 31, 2026 dimensional billing.
func TestP0RedTeam_MultimodalGatingAndCacheWriteReasoningBilling(t *testing.T) {
	rh := newRedteamHarness(t, false)
	cur := time.Date(2026, 1, 5, 12, 0, 0, 0, time.UTC)
	rh.mr.SetTime(cur)
	rh.quotaStore = redisstate.NewBundleQuotaStore(rh.redisClient, "", redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	})
	rh.handlers.SetBundleQuotaStore(rh.quotaStore)

	multimodalBodies := []struct {
		name string
		body string
	}{
		{"image_url", `{"model":"glm-5.3-flash","max_tokens":128,"messages":[{"role":"user","content":[{"type":"text","text":"describe"},{"type":"image_url","image_url":{"url":"https://example.com/huge.png"}}]}]}`},
		{"input_audio", `{"model":"glm-5.3-flash","max_tokens":128,"messages":[{"role":"user","content":[{"type":"input_audio","input_audio":{"data":"AAAA","format":"wav"}}]}]}`},
		{"pdf_file", `{"model":"glm-5.3-flash","max_tokens":128,"messages":[{"role":"user","content":[{"type":"file","file":{"filename":"doc.pdf","file_data":"JVBERi0xLjQK"}}]}]}`},
	}

	// A. tier_free AND promo tier_b MUST reject all multimodal parts with 400 bundle_multimodal_not_allowed.
	for _, tierCase := range []struct {
		name  string
		tier  catalog.BundleTier
		promo bool
	}{
		{"tier_free", testTierFreeTaste, false},
		{"promo_tier_b", testTierB, true},
	} {
		rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
			return BundleEntitlement{
				Subject:     "org-mm:" + tierCase.name,
				OrgID:       "org-mm",
				UserID:      tierCase.name,
				Tier:        tierCase.tier,
				IsPromo:     tierCase.promo,
				AuthMethod:  "tui_jwt",
				Surface:     "omega_tui",
				Interactive: true,
				ClientIP:    "73.162.10.5",
			}, true
		})
		for _, mm := range multimodalBodies {
			hitsBefore := rh.ossProv.hits.Load()
			rec := rh.postChat(mm.body, nil)
			if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "bundle_multimodal_not_allowed") {
				t.Fatalf("%s/%s: expected 400 bundle_multimodal_not_allowed, got %d: %s", tierCase.name, mm.name, rec.Code, rec.Body.String())
			}
			if rh.ossProv.hits.Load() != hitsBefore {
				t.Fatalf("%s/%s: upstream called despite multimodal rejection", tierCase.name, mm.name)
			}
		}
	}

	// B. Paid tier_b allows bounded multimodal (2 images -> 200 OK) and rejects >20 media parts (400 bundle_multimodal_limit_exceeded).
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:    "org-mm:paid-1",
			OrgID:      "org-mm",
			UserID:     "paid-1",
			Tier:       testTierB,
			AuthMethod: "static_api_key",
		}, true
	})
	recPaidOK := rh.postChat(multimodalBodies[0].body, nil)
	if recPaidOK.Code != http.StatusOK {
		t.Fatalf("paid tier_b bounded image should succeed 200 OK, got %d: %s", recPaidOK.Code, recPaidOK.Body.String())
	}
	var tooManyParts []map[string]any
	for i := 0; i < 21; i++ {
		tooManyParts = append(tooManyParts, map[string]any{
			"type":      "image_url",
			"image_url": map[string]string{"url": fmt.Sprintf("https://example.com/%d.png", i)},
		})
	}
	tooManyRaw, _ := json.Marshal(map[string]any{
		"model":      "glm-5.3",
		"max_tokens": 128,
		"messages":   []map[string]any{{"role": "user", "content": tooManyParts}},
	})
	recTooMany := rh.postChat(string(tooManyRaw), nil)
	if recTooMany.Code != http.StatusBadRequest || !strings.Contains(recTooMany.Body.String(), "bundle_multimodal_limit_exceeded") {
		t.Fatalf("paid tier_b with 21 media parts MUST fail 400 bundle_multimodal_limit_exceeded, got %d: %s", recTooMany.Code, recTooMany.Body.String())
	}

	// C. Cache-write + reasoning_tokens exact Dec 31, 2026 dimensional settlement on claude-opus-5.5:
	// Verified list rates for claude-opus-5-5: prompt=4 USD/M, output=20 USD/M, cache_read=0.40 USD/M, cache_write=5 USD/M, reasoning=20 USD/M.
	// Usage returned:
	// - PromptTokens=1,000,000 (of which 200,000 cached read, 300,000 cache write -> 500,000 uncached)
	//   * uncached input: 500k * 4 USD/M   = 2.00 USD (2,000,000 micros)
	//   * cache_read:     200k * 0.40 USD/M = 0.08 USD (  80,000 micros)
	//   * cache_write:    300k * 5.00 USD/M = 1.50 USD (1,500,000 micros)
	// - CompletionTokens=100,000 + ReasoningTokens=40,000:
	//   * NormalizeBundleUsage deducts reasoning from completion when reasoning <= completion:
	//     60k completion * 20 USD/M + 40k reasoning * 20 USD/M = 2.00 USD (2,000,000 micros)
	// Total expected = 5.58 USD = 5,580,000 micros!
	promptDetails := json.RawMessage(`{"cached_tokens":200000}`)
	compDetails := json.RawMessage(`{"reasoning_tokens":40000}`)
	rh.claudeProv.chatFn = func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		return &models.ChatCompletionResponse{
			ID:      "chatcmpl-opus-dim",
			Object:  "chat.completion",
			Created: cur.Unix(),
			Model:   req.Model,
			Choices: []models.Choice{{Index: 0, Message: models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)}, FinishReason: "stop"}},
			Usage: &models.Usage{
				PromptTokens:             1_000_000,
				CompletionTokens:         100_000,
				TotalTokens:              1_100_000,
				PromptTokensDetails:      &promptDetails,
				CacheCreationInputTokens: 300_000,
				CompletionTokensDetails:  &compDetails,
			},
		}, nil
	}
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:        "org-dim:u-opus",
			OrgID:          "org-dim",
			UserID:         "u-opus",
			Tier:           testTierC,
			AuthMethod:     "static_api_key",
			AccountAgeDays: 30,
		}, true
	})
	recDim := rh.postChat(`{"model":"claude-opus-5.5","max_tokens":1000,"messages":[{"role":"user","content":"reason"}]}`, nil)
	if recDim.Code != http.StatusOK {
		t.Fatalf("claude-opus-5.5 request failed: %d %s", recDim.Code, recDim.Body.String())
	}
	snap, err := rh.quotaStore.UsageSnapshot(context.Background(), redisstate.BundleUsageQuery{
		Subject:   "org-dim:u-opus",
		PeriodKey: "2026-01:paid",
	})
	if err != nil {
		t.Fatal(err)
	}
	const wantMicros int64 = 5_580_000
	if snap.FrontierUsedMicros != wantMicros {
		t.Fatalf("FrontierUsedMicros with cache_write+reasoning = %d, want exact %d (5.58 USD)", snap.FrontierUsedMicros, wantMicros)
	}
}

// 5. P0 Red-Team: Hold & concurrency lease TTL MUST always be >= max(max_request_timeout + 60s, 6m).
func TestP0RedTeam_HoldTTLFloorExceedsRequestTimeout(t *testing.T) {
	cases := []struct {
		maxTimeout time.Duration
		wantMin    time.Duration
	}{
		{0, 6 * time.Minute},
		{60 * time.Second, 6 * time.Minute},
		{5 * time.Minute, 6 * time.Minute},
		{8 * time.Minute, 9 * time.Minute},
	}
	for _, tc := range cases {
		h := &Handlers{maxTimeout: tc.maxTimeout}
		got := h.bundleHoldTTL()
		if got != tc.wantMin {
			t.Errorf("bundleHoldTTL(maxTimeout=%v) = %v, want %v", tc.maxTimeout, got, tc.wantMin)
		}
	}
}

// 6. P0 Red-Team: Untrusted X-Omega-Surface / X-Omega-Eval-Flex headers MUST be
// ignored on static API keys, while verified fe1 Console/Eval envelopes AND
// signed HS256 TUI JWTs resolve cleanly through production Server wiring.
func TestP0RedTeam_UntrustedSurfaceHeadersIgnoredAndVerifiedFE1AndTUIJWT(t *testing.T) {
	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	cur := time.Date(2026, 1, 5, 12, 0, 0, 0, time.UTC)
	mr.SetTime(cur)

	const (
		staticKey  = "sk-agentcc-static-spoof-test"
		fe1SeatKey = "sk-agentcc-fe1-synced-seat-key"
		tuiSecret  = "super-strong-tui-jwt-hmac-secret-32b"
	)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:    "static-api-seat",
			Key:     staticKey,
			KeyType: "byok",
			Metadata: map[string]string{
				"org_id":              "org-hdr",
				"user_id":             "u-static",
				"bundle_seat_user_id": "u-static",
				"bundle_tier":         "tier_b",
			},
		},
		{
			Name:    "fe1-synced-seat",
			Key:     fe1SeatKey,
			KeyType: "byok",
			Metadata: map[string]string{
				"org_id":              "org-fe1",
				"user_id":             "u-fe1",
				"bundle_seat_user_id": "u-fe1",
				"bundle_tier":         "tier_b",
			},
		},
	}
	cfg.Routing.OSSBundle = config.OSSBundleConfig{
		Enabled:             true,
		Mode:                "serverless",
		TUIJWTSecret:        tuiSecret,
		PromoCampaignCapUSD: 10000,
		TasteCampaignCapUSD: 2000,
		TasteDailyCapUSD:    100,
		Tiers:               testBundleTierConfigs(),
		ServerlessTargets: map[string][]config.OSSTargetConfig{
			"glm-5.3": {{Provider: "parasail", Priority: 1, ZDRVerified: true}},
		},
	}

	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = reg.Close() })
	ossProv := &mockBundleProvider{id: "parasail", providerType: "parasail"}
	ossProv.chatFn = func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		// On glm-5.3 ($1.40/$4.40): 0 prompt + 1,000,000 completion = $4.40 (4,400,000 micros).
		return &models.ChatCompletionResponse{
			ID:      "chatcmpl-hdr",
			Object:  "chat.completion",
			Created: cur.Unix(),
			Model:   req.Model,
			Choices: []models.Choice{{Index: 0, Message: models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)}, FinishReason: "stop"}},
			Usage:   &models.Usage{PromptTokens: 0, CompletionTokens: 1_000_000, TotalTokens: 1_000_000},
		}, nil
	}
	reg.RegisterProvider("parasail", ossProv, []string{"glm-5.3"})

	ks := auth.NewKeyStore(cfg.Auth)
	engine := pipeline.NewEngine(authplugin.New(ks, true))
	srv := New(cfg, "", reg, engine, ks, nil, nil, nil, nil, nil, nil, rc)
	t.Cleanup(func() { _ = srv.Shutdown(context.Background()) })
	srv.SetBundleQuotaStore(redisstate.NewBundleQuotaStore(rc, cfg.Redis.Prefix, redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	}))

	// A. Static API key spoofing X-Omega-Surface: omega_eval + X-Omega-Eval-Flex: 1 MUST be ignored:
	//    recorded under "api" surface and charged full 1.0x ($4.40 = 4,400,000 micros, NOT 0.5x $2.20!).
	spoofReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		strings.NewReader(`{"model":"glm-5.3","max_tokens":500,"messages":[{"role":"user","content":"spoof"}]}`))
	spoofReq.Header.Set("Authorization", "Bearer "+staticKey)
	spoofReq.Header.Set("Content-Type", "application/json")
	spoofReq.Header.Set("X-Omega-Surface", "omega_eval")
	spoofReq.Header.Set("X-Omega-Eval-Flex", "1")
	spoofRec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(spoofRec, spoofReq)
	if spoofRec.Code != http.StatusOK {
		t.Fatalf("static key chat failed: %d %s", spoofRec.Code, spoofRec.Body.String())
	}
	snapStatic, err := srv.bundleQuota.UsageSnapshot(context.Background(), redisstate.BundleUsageQuery{
		Subject:   "org-hdr:u-static",
		PeriodKey: "2026-01:paid",
	})
	if err != nil {
		t.Fatal(err)
	}
	if snapStatic.BySurface[redisstate.SurfaceAPI].Requests != 1 || snapStatic.BySurface[redisstate.SurfaceOmegaEval].Requests != 0 {
		t.Fatalf("untrusted X-Omega-Surface header spoofed surface attribution: %+v", snapStatic.BySurface)
	}
	if got := snapStatic.UsedMicrosByModel["glm-5.3"]; got != 4_400_000 {
		t.Fatalf("untrusted X-Omega-Eval-Flex altered charge: got %d micros, want full 1.0x 4400000", got)
	}

	// B. Verified fe1 Eval envelope resolves synced seat entitlement via KeyStore.BundleSeatMetadata
	//    AND legitimately records under omega_eval with 0.5x flex discount ($2.20 = 2,200,000 micros)!
	fe1Req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		strings.NewReader(`{"model":"glm-5.3","max_tokens":500,"messages":[{"role":"user","content":"eval"}]}`))
	fe1Req.Header.Set("Content-Type", "application/json")
	fe1Req.Header.Set("X-Omega-Eval-Flex", "1")
	fe1Claims := auth.EnvelopeClaims{
		ID:        "eval-grant-1",
		Kind:      "eval-run",
		Scope:     "eval-run",
		Org:       "org-fe1",
		User:      "u-fe1",
		Workspace: "-",
		Exp:       time.Now().Add(time.Hour).Unix(),
	}
	fe1Req = fe1Req.WithContext(auth.WithDelegatedPrincipal(fe1Req.Context(), fe1Claims, "verified-grant"))
	fe1Rec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(fe1Rec, fe1Req)
	if fe1Rec.Code != http.StatusOK {
		t.Fatalf("verified fe1 eval request failed: %d %s", fe1Rec.Code, fe1Rec.Body.String())
	}
	snapFE1, err := srv.bundleQuota.UsageSnapshot(context.Background(), redisstate.BundleUsageQuery{
		Subject:   "org-fe1:u-fe1",
		PeriodKey: "2026-01:paid",
	})
	if err != nil {
		t.Fatal(err)
	}
	if snapFE1.BySurface[redisstate.SurfaceOmegaEval].Requests != 1 {
		t.Fatalf("verified fe1 eval envelope not attributed to omega_eval: %+v", snapFE1.BySurface)
	}
	if got := snapFE1.UsedMicrosByModel["glm-5.3"]; got != 2_200_000 {
		t.Fatalf("verified fe1 eval flex should charge 0.5x (2200000 micros), got %d", got)
	}

	// C. Signed HS256 TUI JWT authenticates cleanly through KeyAuthScoped + auth plugin + /v1/bundle/usage,
	//    while tampered or expired JWTs are rejected 401!
	validJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub":         "u-tui",
		"org_id":      "org-tui",
		"user_id":     "u-tui",
		"bundle_tier": "tier_b",
		"fam":         "fam-tui-valid-1",
		"exp":         time.Now().Add(time.Hour).Unix(),
	})
	tuiReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		strings.NewReader(`{"model":"glm-5.3","max_tokens":500,"messages":[{"role":"user","content":"tui"}]}`))
	tuiReq.Header.Set("Authorization", "Bearer "+validJWT)
	tuiReq.Header.Set("Content-Type", "application/json")
	tuiRec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(tuiRec, tuiReq)
	if tuiRec.Code != http.StatusOK {
		t.Fatalf("valid TUI JWT chat failed: %d %s", tuiRec.Code, tuiRec.Body.String())
	}
	tuiUsageReq := httptest.NewRequest(http.MethodGet, "/v1/bundle/usage", nil)
	tuiUsageReq.Header.Set("Authorization", "Bearer "+validJWT)
	tuiUsageRec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(tuiUsageRec, tuiUsageReq)
	if tuiUsageRec.Code != http.StatusOK || !strings.Contains(tuiUsageRec.Body.String(), `"subject":"org-tui:u-tui"`) {
		t.Fatalf("valid TUI JWT /v1/bundle/usage failed: %d %s", tuiUsageRec.Code, tuiUsageRec.Body.String())
	}

	tamperedJWT := signTestTUIJWT(t, "wrong-secret-completely-different", map[string]any{
		"sub":         "u-evil",
		"org_id":      "org-evil",
		"user_id":     "u-evil",
		"bundle_tier": "tier_c",
		"exp":         time.Now().Add(time.Hour).Unix(),
	})
	badReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		strings.NewReader(`{"model":"glm-5.3","max_tokens":100,"messages":[{"role":"user","content":"bad"}]}`))
	badReq.Header.Set("Authorization", "Bearer "+tamperedJWT)
	badRec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(badRec, badReq)
	if badRec.Code != http.StatusUnauthorized {
		t.Fatalf("tampered TUI JWT MUST fail 401, got %d: %s", badRec.Code, badRec.Body.String())
	}
}

// 7. P0 Red-Team: Multi-harness support (/v1/messages for Claude Code AND
// /v1/responses for Codex CLI) through the exact same bundle quota engine, PLUS
// non-bundle model passthrough when billing_mode == bundle_then_wallet.
func TestP0RedTeam_MultiHarnessMessagesAndResponsesAndBundleThenWalletPassthrough(t *testing.T) {
	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	cur := time.Date(2026, 1, 5, 12, 0, 0, 0, time.UTC)
	mr.SetTime(cur)

	const (
		keyBundleOnly   = "sk-agentcc-harness-bundle-only"
		keyBundleWallet = "sk-agentcc-harness-bundle-wallet"
	)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:    "all100-bundle-only",
			Key:     keyBundleOnly,
			KeyType: "byok",
			Metadata: map[string]string{
				"org_id":                  "org-mh",
				"user_id":                 "u-only",
				"bundle_seat_user_id":     "u-only",
				"bundle_tier":             "tier_c",
				"bundle_account_age_days": "30",
				"billing_mode":            "bundle_only",
			},
		},
		{
			Name:    "all100-bundle-then-wallet",
			Key:     keyBundleWallet,
			KeyType: "byok",
			Metadata: map[string]string{
				"org_id":                  "org-mh",
				"user_id":                 "u-wallet",
				"bundle_seat_user_id":     "u-wallet",
				"bundle_tier":             "tier_c",
				"bundle_account_age_days": "30",
				"billing_mode":            "bundle_then_wallet",
			},
		},
	}
	cfg.Routing.OSSBundle = config.OSSBundleConfig{
		Enabled:             true,
		Mode:                "serverless",
		PromoCampaignCapUSD: 10000,
		TasteCampaignCapUSD: 2000,
		TasteDailyCapUSD:    100,
		Tiers:               testBundleTierConfigs(),
		ServerlessTargets: map[string][]config.OSSTargetConfig{
			"glm-5.3": {{Provider: "parasail", Priority: 1, ZDRVerified: true}},
		},
	}

	// Org-owned BYOK OpenAI upstream for non-bundle model passthrough (o3-mini)
	// when billing_mode == bundle_then_wallet (org API key layered onto base URL).
	byokOpenAI := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if strings.HasSuffix(r.URL.Path, "/responses") {
			_, _ = w.Write([]byte(`{"id":"resp_byok_1","object":"response","status":"completed","model":"o3-mini","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"wallet-ok"}]}],"usage":{"input_tokens":100,"output_tokens":50,"total_tokens":150}}`))
			return
		}
		_, _ = w.Write([]byte(`{"id":"chatcmpl-byok-1","object":"chat.completion","created":1767614400,"model":"o3-mini","choices":[{"index":0,"message":{"role":"assistant","content":"wallet-ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":100,"completion_tokens":50,"total_tokens":150}}`))
	}))
	t.Cleanup(byokOpenAI.Close)

	autoDiscOff := false
	cfg.Providers = map[string]config.ProviderConfig{
		"byok-openai": {
			BaseURL:      byokOpenAI.URL,
			APIKey:       "op-placeholder-key",
			APIFormat:    "openai",
			Models:       []string{"o3-mini"},
			AutoDiscover: &autoDiscOff,
		},
	}

	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = reg.Close() })

	ossProv := &mockOSSResponsesProvider{mockBundleProvider: mockBundleProvider{id: "parasail", providerType: "parasail"}}
	anthProv := &mockAnthropicHarnessProvider{mockBundleProvider: mockBundleProvider{id: "anthropic", providerType: "anthropic"}}
	oaiProv := &mockOSSResponsesProvider{mockBundleProvider: mockBundleProvider{id: "openai", providerType: "openai"}}

	reg.RegisterProvider("parasail", ossProv, []string{"glm-5.3"})
	reg.RegisterProvider("anthropic", anthProv, []string{"claude-opus-5.5"})
	reg.RegisterProvider("openai", oaiProv, []string{"gpt-6.3-astra"})

	tenants := tenant.NewStore()
	tenants.Set("org-mh", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"byok-openai": {
				APIKey:  "sk-org-byok-o3-key",
				Enabled: true,
				Models:  []string{"o3-mini"},
			},
		},
	})

	ks := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", reg, pipeline.NewEngine(), ks, nil, nil, nil, nil, tenants, nil, rc)
	t.Cleanup(func() { _ = srv.Shutdown(context.Background()) })
	srv.SetBundleQuotaStore(redisstate.NewBundleQuotaStore(rc, cfg.Redis.Prefix, redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	}))

	post := func(path, key, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}

	// A. /v1/messages with OSS model glm-5.3 (Claude Code -> canonical chat + ZDR OSS routing).
	recMsgOSS := post("/v1/messages", keyBundleOnly, `{"model":"glm-5.3","max_tokens":256,"messages":[{"role":"user","content":"hello claude code"}]}`)
	if recMsgOSS.Code != http.StatusOK {
		t.Fatalf("POST /v1/messages (glm-5.3) failed: %d %s", recMsgOSS.Code, recMsgOSS.Body.String())
	}
	if recMsgOSS.Header().Get("X-Omega-Bundle-Funding") != "oss_bundle" {
		t.Errorf("/v1/messages (glm-5.3) X-Omega-Bundle-Funding = %q, want oss_bundle", recMsgOSS.Header().Get("X-Omega-Bundle-Funding"))
	}
	if ossProv.hits.Load() != 1 {
		t.Fatalf("expected parasail OSS hit for /v1/messages glm-5.3, got %d", ossProv.hits.Load())
	}

	// B. /v1/messages with Frontier model claude-opus-5.5 (Claude Code -> native Anthropic!).
	recMsgFrontier := post("/v1/messages", keyBundleOnly, `{"model":"claude-opus-5.5","max_tokens":256,"messages":[{"role":"user","content":"hello opus"}]}`)
	if recMsgFrontier.Code != http.StatusOK {
		t.Fatalf("POST /v1/messages (claude-opus-5.5) failed: %d %s", recMsgFrontier.Code, recMsgFrontier.Body.String())
	}
	if recMsgFrontier.Header().Get("X-Omega-Bundle-Funding") != "all_models_bundle" {
		t.Errorf("/v1/messages (claude-opus-5.5) X-Omega-Bundle-Funding = %q, want all_models_bundle", recMsgFrontier.Header().Get("X-Omega-Bundle-Funding"))
	}
	if anthProv.anthHits.Load() != 1 {
		t.Fatalf("expected native Anthropic hit for /v1/messages claude-opus-5.5, got %d", anthProv.anthHits.Load())
	}

	// C. /v1/responses with Frontier model gpt-6.3-astra (Codex CLI).
	recRespFrontier := post("/v1/responses", keyBundleOnly, `{"model":"gpt-6.3-astra","max_output_tokens":256,"input":"hello codex"}`)
	if recRespFrontier.Code != http.StatusOK {
		t.Fatalf("POST /v1/responses (gpt-6.3-astra) failed: %d %s", recRespFrontier.Code, recRespFrontier.Body.String())
	}
	if recRespFrontier.Header().Get("X-Omega-Bundle-Funding") != "all_models_bundle" {
		t.Errorf("/v1/responses (gpt-6.3-astra) X-Omega-Bundle-Funding = %q, want all_models_bundle", recRespFrontier.Header().Get("X-Omega-Bundle-Funding"))
	}
	if oaiProv.respHits.Load() != 1 {
		t.Fatalf("expected OpenAI Responses hit for gpt-6.3-astra, got %d", oaiProv.respHits.Load())
	}

	// D. /v1/responses with OSS model glm-5.3 (Codex CLI on OSS).
	recRespOSS := post("/v1/responses", keyBundleOnly, `{"model":"glm-5.3","max_output_tokens":256,"input":"hello codex oss"}`)
	if recRespOSS.Code != http.StatusOK {
		t.Fatalf("POST /v1/responses (glm-5.3) failed: %d %s", recRespOSS.Code, recRespOSS.Body.String())
	}
	if recRespOSS.Header().Get("X-Omega-Bundle-Funding") != "oss_bundle" {
		t.Errorf("/v1/responses (glm-5.3) X-Omega-Bundle-Funding = %q, want oss_bundle", recRespOSS.Header().Get("X-Omega-Bundle-Funding"))
	}
	if ossProv.respHits.Load() != 1 {
		t.Fatalf("expected parasail Responses hit for glm-5.3, got %d", ossProv.respHits.Load())
	}

	// Verify BOTH OSS and Frontier quota were actually deducted for u-only!
	snap, err := srv.bundleQuota.UsageSnapshot(context.Background(), redisstate.BundleUsageQuery{
		Subject:   "org-mh:u-only",
		PeriodKey: "2026-01:paid",
	})
	if err != nil {
		t.Fatal(err)
	}
	if snap.OSSPoolUsedUnits <= 0 || snap.FrontierUsedMicros <= 0 {
		t.Fatalf("expected both OSS and Frontier usage recorded from /v1/messages & /v1/responses, got oss=%d frontier=%d",
			snap.OSSPoolUsedUnits, snap.FrontierUsedMicros)
	}

	// E. Non-bundle model (o3-mini):
	//    - bundle_only MUST reject 403 bundle_model_excluded across /v1/chat/completions and /v1/responses!
	//    - bundle_then_wallet MUST pass cleanly through (200 OK) without bundle funding header!
	recExclChat := post("/v1/chat/completions", keyBundleOnly, `{"model":"o3-mini","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`)
	if recExclChat.Code != http.StatusForbidden || !strings.Contains(recExclChat.Body.String(), "bundle_model_excluded") {
		t.Fatalf("bundle_only o3-mini chat MUST fail 403 bundle_model_excluded, got %d: %s", recExclChat.Code, recExclChat.Body.String())
	}
	recExclResp := post("/v1/responses", keyBundleOnly, `{"model":"o3-mini","max_output_tokens":64,"input":"hi"}`)
	if recExclResp.Code != http.StatusForbidden || !strings.Contains(recExclResp.Body.String(), "bundle_model_excluded") {
		t.Fatalf("bundle_only o3-mini responses MUST fail 403 bundle_model_excluded, got %d: %s", recExclResp.Code, recExclResp.Body.String())
	}

	recPassChat := post("/v1/chat/completions", keyBundleWallet, `{"model":"o3-mini","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`)
	if recPassChat.Code != http.StatusOK {
		t.Fatalf("bundle_then_wallet o3-mini chat MUST pass through 200 OK, got %d: %s", recPassChat.Code, recPassChat.Body.String())
	}
	if recPassChat.Header().Get("X-Omega-Bundle-Funding") != "" {
		t.Errorf("non-bundle passthrough should not emit X-Omega-Bundle-Funding, got %q", recPassChat.Header().Get("X-Omega-Bundle-Funding"))
	}
	recPassResp := post("/v1/responses", keyBundleWallet, `{"model":"o3-mini","max_output_tokens":64,"input":"hi"}`)
	if recPassResp.Code != http.StatusOK {
		t.Fatalf("bundle_then_wallet o3-mini responses MUST pass through 200 OK, got %d: %s", recPassResp.Code, recPassResp.Body.String())
	}
}

// 8. P0 Red-Team: Multi-pool tier ZERO double-billing — when funded by all_models_bundle,
// credits.Plugin / spendguard.Plugin MUST bypass managed-credit OrgLedger holds
// and settlement completely!
func TestP0RedTeam_All100ZeroDoubleBillingAgainstManagedOrgLedger(t *testing.T) {
	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	cur := time.Date(2026, 1, 5, 12, 0, 0, 0, time.UTC)
	mr.SetTime(cur)

	orgLedger := credits.NewOrgLedger(billing.NewMemoryLedger())
	const initialGrantMicros int64 = 50_000_000 // $50.00
	if _, err := orgLedger.Grant(context.Background(), "org-max100", billing.GrantPush{
		GrantedTotalMicros: initialGrantMicros,
		Version:            1,
	}); err != nil {
		t.Fatal(err)
	}

	ks := auth.NewKeyStore(config.AuthConfig{Enabled: false})
	creditsPlug := credits.New(true, ks)
	creditsPlug.SetOrgLedger(orgLedger, true)
	cSettings := credits.DefaultSettings()
	cSettings.MarkupPercent = 0
	creditsPlug.SetSettings(cSettings)
	creditsPlug.SetPrices(func(string, string, string) (models.PriceCard, bool) {
		return models.PriceCard{Prompt: 0.000004, Completion: 0.000020}, true
	})
	sgPlug := spendguard.New(spendguard.NewGuard(redisstate.NewSpendGuardStore(rc, ""), config.SpendGuardConfig{}), func(*models.RequestContext) int64 { return 2_000_000 })

	// Pipeline plugin that simulates managed routing marking billing_mode=managed + cost=$2.00.
	managedMarker := &testInlinePlugin{
		name:     "managed-marker",
		priority: 100,
		preFn: func(_ context.Context, rctx *models.RequestContext) pipeline.PluginResult {
			rctx.Metadata["org_id"] = "org-max100"
			rctx.Metadata["billing_mode"] = models.BillingModeManaged
			return pipeline.ResultContinue()
		},
		postFn: func(_ context.Context, rctx *models.RequestContext) pipeline.PluginResult {
			rctx.Metadata["cost"] = "2.000000"
			rctx.Billing.BilledMicros = 2_000_000
			return pipeline.ResultContinue()
		},
	}

	engine := pipeline.NewEngine(managedMarker, sgPlug, creditsPlug)

	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = reg.Close() })
	claudeProv := &mockBundleProvider{id: "anthropic", providerType: "anthropic"}
	claudeProv.chatFn = func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		return &models.ChatCompletionResponse{
			ID:      "chatcmpl-max100",
			Object:  "chat.completion",
			Created: cur.Unix(),
			Model:   req.Model,
			Choices: []models.Choice{{Index: 0, Message: models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)}, FinishReason: "stop"}},
			Usage:   &models.Usage{PromptTokens: 250_000, CompletionTokens: 50_000, TotalTokens: 300_000}, // $1 + $1 = $2.00
		}, nil
	}
	oaiProv := &mockBundleProvider{id: "openai", providerType: "openai"}
	reg.RegisterProvider("anthropic", claudeProv, []string{"claude-opus-5.5"})
	reg.RegisterProvider("openai", oaiProv, []string{"o3-mini"})

	quotaStore := redisstate.NewBundleQuotaStore(rc, "", redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	})
	h := NewHandlers(reg, engine, 10<<20, 30*time.Second, 60*time.Second, nil, nil, nil, nil, nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, nil, nil, nil)
	h.SetBundleEnabled(true)
	h.SetBundlePolicyRegistry(buildBundlePolicyRegistry(config.OSSBundleConfig{Tiers: testBundleTierConfigs()}))
	h.SetBundleQuotaStore(quotaStore)
	bmWallet, _ := keyscope.ParseBillingMode(map[string]string{keyscope.MetaBillingMode: keyscope.BillingModeBundleThenWallet})
	h.SetBundleResolver(func(r *http.Request, rctx *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:        "org-max100:u-1",
			OrgID:          "org-max100",
			UserID:         "u-1",
			Tier:           testTierC,
			AuthMethod:     "static_api_key",
			BillingMode:    bmWallet,
			BillingModeSet: true,
			AccountAgeDays: 30,
		}, true
	})

	// 1. Call claude-opus-5.5 funded by all_models_bundle: Frontier pool MUST debit $2.00,
	//    while OrgLedger MUST remain untouched at exact $50.00 (0 spent, 0 held)!
	req1 := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		strings.NewReader(`{"model":"claude-opus-5.5","max_tokens":500,"messages":[{"role":"user","content":"bundle"}]}`))
	req1 = req1.WithContext(models.WithRequestID(req1.Context(), "req-bundle-opus"))
	rec1 := httptest.NewRecorder()
	h.ChatCompletion(rec1, req1)
	if rec1.Code != http.StatusOK {
		t.Fatalf("claude-opus-5.5 bundle call failed: %d %s", rec1.Code, rec1.Body.String())
	}
	acctAfterBundle, err := orgLedger.Account(context.Background(), "org-max100")
	if err != nil {
		t.Fatal(err)
	}
	if acctAfterBundle.SpentMicros != 0 || acctAfterBundle.HeldMicros != 0 || acctAfterBundle.AvailableMicros() != initialGrantMicros {
		t.Fatalf("DOUBLE BILLING DETECTED! OrgLedger mutated during all_models_bundle call: %+v", acctAfterBundle)
	}
	snap, err := quotaStore.UsageSnapshot(context.Background(), redisstate.BundleUsageQuery{
		Subject:   "org-max100:u-1",
		PeriodKey: "2026-01:paid",
	})
	if err != nil {
		t.Fatal(err)
	}
	if snap.FrontierUsedMicros != 2_000_000 {
		t.Fatalf("expected Frontier bundle pool debited 2,000,000 micros ($2.00), got %d", snap.FrontierUsedMicros)
	}

	// 2. Call non-bundle model o3-mini (passes through under bundle_then_wallet):
	//    OrgLedger MUST debit normally ($2.00)!
	req2 := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		strings.NewReader(`{"model":"o3-mini","max_tokens":500,"messages":[{"role":"user","content":"wallet"}]}`))
	req2 = req2.WithContext(models.WithRequestID(req2.Context(), "req-wallet-o3"))
	rec2 := httptest.NewRecorder()
	h.ChatCompletion(rec2, req2)
	if rec2.Code != http.StatusOK {
		t.Fatalf("o3-mini wallet call failed: %d %s", rec2.Code, rec2.Body.String())
	}
	acctAfterWallet, err := orgLedger.Account(context.Background(), "org-max100")
	if err != nil {
		t.Fatal(err)
	}
	if acctAfterWallet.SpentMicros != 2_000_000 {
		t.Fatalf("expected non-bundle wallet call to debit OrgLedger 2,000,000 micros, got %+v", acctAfterWallet)
	}
}

type testInlinePlugin struct {
	name     string
	priority int
	preFn    func(context.Context, *models.RequestContext) pipeline.PluginResult
	postFn   func(context.Context, *models.RequestContext) pipeline.PluginResult
}

func (p *testInlinePlugin) Name() string      { return p.name }
func (p *testInlinePlugin) Priority() int     { return p.priority }
func (p *testInlinePlugin) PostPriority() int { return 1 }
func (p *testInlinePlugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if p.preFn != nil {
		return p.preFn(ctx, rc)
	}
	return pipeline.ResultContinue()
}
func (p *testInlinePlugin) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if p.postFn != nil {
		return p.postFn(ctx, rc)
	}
	return pipeline.ResultContinue()
}

// 9. P0 Red-Team: ZDR content-free logging — even with IncludeBodies=true on
// BOTH logging.Plugin (+ LogFlusher webhook) AND otel.Plugin (+ OTLP collector),
// prompt and completion text NEVER appear anywhere in emitted logs or spans!
func TestP0RedTeam_ZDRContentFreeLoggingAndOTelRedaction(t *testing.T) {
	const (
		secretPrompt     = "SECRET_ZDR_PROMPT_DO_NOT_LOG_9911"
		secretCompletion = "SECRET_ZDR_COMPLETION_DO_NOT_LOG_8822"
	)

	var mu sync.Mutex
	var webhookPayloads []string
	webhookSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		mu.Lock()
		webhookPayloads = append(webhookPayloads, string(body))
		mu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	defer webhookSrv.Close()

	var otlpPayloads []string
	otlpSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		mu.Lock()
		otlpPayloads = append(otlpPayloads, string(body))
		mu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	defer otlpSrv.Close()

	logPlug := logging.New(config.RequestLoggingConfig{
		Enabled:       true,
		IncludeBodies: true, // aggressively ON — bundle ZDR MUST override!
		BufferSize:    64,
		Workers:       1,
	}, nil)
	flusher := logging.NewLogFlusher(webhookSrv.URL, "", time.Minute, 100)
	logPlug.SetFlusher(flusher)

	otPlug := otelplugin.New(config.OTelConfig{
		Enabled:       true,
		Exporter:      "otlp",
		Endpoint:      otlpSrv.URL,
		SampleRate:    1.0,
		IncludeBodies: true, // aggressively ON — bundle ZDR MUST override!
		FlushInterval: time.Minute,
	})

	rh := newRedteamHarness(t, false)
	rh.ossProv.chatFn = func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		return &models.ChatCompletionResponse{
			ID:      "chatcmpl-zdr",
			Object:  "chat.completion",
			Created: time.Now().Unix(),
			Model:   req.Model,
			Choices: []models.Choice{{Index: 0, Message: models.Message{Role: "assistant", Content: json.RawMessage(`"` + secretCompletion + `"`)}, FinishReason: "stop"}},
			Usage:   &models.Usage{PromptTokens: 50, CompletionTokens: 25, TotalTokens: 75},
		}, nil
	}
	rh.handlers.engine = pipeline.NewEngine(otPlug, logPlug)
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:    "org-zdr:u-1",
			OrgID:      "org-zdr",
			UserID:     "u-1",
			Tier:       testTierB,
			AuthMethod: "static_api_key",
		}, true
	})

	rec := rh.postChat(`{"model":"glm-5.3","max_tokens":128,"messages":[{"role":"user","content":"`+secretPrompt+`"}]}`, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("ZDR bundle chat failed: %d %s", rec.Code, rec.Body.String())
	}

	flusher.Close(context.Background())
	otPlug.Close()

	mu.Lock()
	defer mu.Unlock()
	if len(webhookPayloads) == 0 {
		t.Fatal("expected body-free metering webhook payload to be flushed")
	}
	for _, p := range webhookPayloads {
		if strings.Contains(p, secretPrompt) || strings.Contains(p, secretCompletion) {
			t.Fatalf("ZDR VIOLATION! Prompt or completion leaked into webhook log payload: %s", p)
		}
		if !strings.Contains(p, `"gateway_log_storage_mode":"off"`) {
			t.Fatalf("expected gateway_log_storage_mode=off marker in ZDR log payload: %s", p)
		}
	}
	if len(otlpPayloads) == 0 {
		t.Fatal("expected OTLP span payload to be exported")
	}
	for _, p := range otlpPayloads {
		if strings.Contains(p, secretPrompt) || strings.Contains(p, secretCompletion) {
			t.Fatalf("ZDR VIOLATION! Prompt or completion leaked into OTel span: %s", p)
		}
	}
}

// 10. P0 Red-Team: POST /-/bundle/revoke HTTP admin route (seat revoke, restore,
// org-wide revoke), HTTP 404 failover across OSS ZDR targets, AND loading
// config.oss-bundle.example.yaml with per-provider model_override.
func TestP0RedTeam_AdminBundleRevokeHTTPAnd404FailoverAndExampleYAML(t *testing.T) {
	// A. Validate config.oss-bundle.example.yaml parses cleanly, includes 404 in
	//    failover status codes, and overrides DeepInfra glm-5.3 -> zai-org/GLM-5.3.
	t.Setenv("AGENTCC_ADMIN_TOKEN", "f9a1c3e5b7d20486193a5c7e9b1d3f50a2c4e68091b3d5f7")
	examplePath := filepath.Join("..", "..", "config.oss-bundle.example.yaml")
	exampleCfg, err := config.Load(examplePath)
	if err != nil {
		t.Fatalf("config.Load(%s) failed: %v", examplePath, err)
	}
	has404 := false
	for _, code := range exampleCfg.Routing.Failover.OnStatusCodes {
		if code == http.StatusNotFound {
			has404 = true
			break
		}
	}
	if !has404 {
		t.Fatalf("config.oss-bundle.example.yaml missing 404 in routing.failover.on_status_codes: %v", exampleCfg.Routing.Failover.OnStatusCodes)
	}
	foundDeepInfraOverride := false
	for _, tgt := range exampleCfg.Routing.OSSBundle.ServerlessTargets["glm-5.3"] {
		if tgt.Provider == "deepinfra" && tgt.ModelOverride == "zai-org/GLM-5.3" {
			foundDeepInfraOverride = true
			break
		}
	}
	if !foundDeepInfraOverride {
		t.Fatalf("config.oss-bundle.example.yaml missing deepinfra model_override zai-org/GLM-5.3 for glm-5.3: %+v",
			exampleCfg.Routing.OSSBundle.ServerlessTargets["glm-5.3"])
	}

	// B. Spin up a real Server with POST /-/bundle/revoke AND 404 failover
	//    (deepinfra returns 404 -> fails over to parasail 200 OK!).
	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	const (
		adminTok = "admin-revoke-tok"
		seatKey1 = "sk-agentcc-revoke-seat-1"
		seatKey2 = "sk-agentcc-revoke-seat-2"
	)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Admin.Token = adminTok
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name: "seat-1", Key: seatKey1, KeyType: "byok",
			Metadata: map[string]string{
				"org_id": "org-rev", "user_id": "u-1", "bundle_seat_user_id": "u-1", "bundle_tier": "tier_b",
			},
		},
		{
			Name: "seat-2", Key: seatKey2, KeyType: "byok",
			Metadata: map[string]string{
				"org_id": "org-rev", "user_id": "u-2", "bundle_seat_user_id": "u-2", "bundle_tier": "tier_b",
			},
		},
	}
	cfg.Routing.OSSBundle = config.OSSBundleConfig{
		Enabled:             true,
		Mode:                "serverless",
		PromoCampaignCapUSD: 10000,
		TasteCampaignCapUSD: 2000,
		TasteDailyCapUSD:    100,
		Tiers:               testBundleTierConfigs(),
		ServerlessTargets: map[string][]config.OSSTargetConfig{
			"glm-5.3": {
				{Provider: "deepinfra", Priority: 1, Weight: 100, ModelOverride: "zai-org/GLM-5.3", ZDRVerified: true},
				{Provider: "parasail", Priority: 2, Weight: 100, ModelOverride: "zai-org/GLM-5.3", ZDRVerified: true},
			},
		},
	}

	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = reg.Close() })

	deepinfraProv := &mockBundleProvider{id: "deepinfra", providerType: "deepinfra"}
	deepinfraProv.chatFn = func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		return nil, &models.APIError{Status: http.StatusNotFound, UpstreamStatus: http.StatusNotFound, ProviderStatus: http.StatusNotFound, Type: models.ErrTypeNotFound, Code: "model_not_found", Message: "upstream 404"}
	}
	parasailProv := &mockBundleProvider{id: "parasail", providerType: "parasail"}
	reg.RegisterProvider("deepinfra", deepinfraProv, []string{"glm-5.3", "zai-org/GLM-5.3"})
	reg.RegisterProvider("parasail", parasailProv, []string{"glm-5.3", "zai-org/GLM-5.3"})

	// Org-owned BYOK OpenAI upstream for non-bundle model passthrough (o3-mini)
	// when billing_mode == bundle_then_wallet.
	byokOpenAI := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if strings.HasSuffix(r.URL.Path, "/responses") {
			_, _ = w.Write([]byte(`{"id":"resp_byok_1","object":"response","status":"completed","model":"o3-mini","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"byok-ok"}]}],"usage":{"input_tokens":100,"output_tokens":50,"total_tokens":150}}`))
			return
		}
		_, _ = w.Write([]byte(`{"id":"chatcmpl-byok-1","object":"chat.completion","created":1767614400,"model":"o3-mini","choices":[{"index":0,"message":{"role":"assistant","content":"byok-ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":100,"completion_tokens":50,"total_tokens":150}}`))
	}))
	t.Cleanup(byokOpenAI.Close)

	cfg.OrgProviders.AllowPrivateURLs = true
	tenants := tenant.NewStore()
	tenants.Set("org-mh", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"openai": {
				APIKey:    "sk-org-byok-o3",
				BaseURL:   byokOpenAI.URL,
				APIFormat: "openai",
				Models:    []string{"o3-mini"},
				Enabled:   true,
			},
		},
	})

	ks := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", reg, pipeline.NewEngine(), ks, nil, nil, nil, nil, tenants, nil, rc)
	t.Cleanup(func() { _ = srv.Shutdown(context.Background()) })

	chatAs := func(key string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
			strings.NewReader(`{"model":"glm-5.3","max_tokens":128,"messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}

	// 1. Primary deepinfra returns 404 -> MUST fail over automatically to parasail (200 OK) with ModelOverride applied!
	recOK := chatAs(seatKey1)
	if recOK.Code != http.StatusOK {
		t.Fatalf("expected 404 failover from deepinfra -> parasail to return 200 OK, got %d: %s", recOK.Code, recOK.Body.String())
	}
	if deepinfraProv.hits.Load() != 1 || parasailProv.hits.Load() != 1 {
		t.Fatalf("expected 1 deepinfra attempt + 1 parasail failover hit, got deepinfra=%d parasail=%d",
			deepinfraProv.hits.Load(), parasailProv.hits.Load())
	}
	parasailProv.lastReqMu.Lock()
	gotOverride := parasailProv.lastReq.Model
	parasailProv.lastReqMu.Unlock()
	if gotOverride != "zai-org/GLM-5.3" {
		t.Fatalf("expected per-provider model_override zai-org/GLM-5.3 sent to parasail, got %q", gotOverride)
	}

	// 2. Unauthenticated POST /-/bundle/revoke MUST fail 401/403.
	unauthRev := httptest.NewRecorder()
	srv.adminRouter.ServeHTTP(unauthRev, httptest.NewRequest(http.MethodPost, "/-/bundle/revoke",
		strings.NewReader(`{"org_id":"org-rev","user_id":"u-1"}`)))
	if unauthRev.Code != http.StatusUnauthorized && unauthRev.Code != http.StatusForbidden {
		t.Fatalf("unauthenticated POST /-/bundle/revoke: status=%d want 401/403", unauthRev.Code)
	}

	postRevoke := func(body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/-/bundle/revoke", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+adminTok)
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		srv.adminRouter.ServeHTTP(rec, req)
		return rec
	}

	// 3. Seat-specific revoke via HTTP -> seat-1 blocked 403 bundle_revoked, seat-2 still 200 OK!
	if rec := postRevoke(`{"org_id":"org-rev","user_id":"u-1","reason":"stripe_dispute"}`); rec.Code != http.StatusOK {
		t.Fatalf("POST /-/bundle/revoke seat-1 failed: %d %s", rec.Code, rec.Body.String())
	}
	if rec := chatAs(seatKey1); rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "bundle_revoked") {
		t.Fatalf("revoked seat-1 MUST fail 403 bundle_revoked, got %d: %s", rec.Code, rec.Body.String())
	}
	if rec := chatAs(seatKey2); rec.Code != http.StatusOK {
		t.Fatalf("unrevoked seat-2 MUST still succeed 200 OK, got %d: %s", rec.Code, rec.Body.String())
	}

	// 4. Dispute-won restore (revoked: false) -> seat-1 restored immediately to 200 OK!
	if rec := postRevoke(`{"org_id":"org-rev","user_id":"u-1","revoked":false,"reason":"dispute_won"}`); rec.Code != http.StatusOK {
		t.Fatalf("POST /-/bundle/revoke restore failed: %d %s", rec.Code, rec.Body.String())
	}
	if rec := chatAs(seatKey1); rec.Code != http.StatusOK {
		t.Fatalf("restored seat-1 MUST succeed 200 OK, got %d: %s", rec.Code, rec.Body.String())
	}

	// 5. Org-wide revoke -> BOTH seat-1 and seat-2 blocked 403 bundle_revoked!
	if rec := postRevoke(`{"org_id":"org-rev","reason":"chargeback"}`); rec.Code != http.StatusOK {
		t.Fatalf("POST /-/bundle/revoke org-wide failed: %d %s", rec.Code, rec.Body.String())
	}
	for i, k := range []string{seatKey1, seatKey2} {
		if rec := chatAs(k); rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "bundle_revoked") {
			t.Fatalf("org-revoked seat-%d MUST fail 403 bundle_revoked, got %d: %s", i+1, rec.Code, rec.Body.String())
		}
	}
}

// 11. P0 Red-Team: Fleet-wide Redis-backed POST /-/oss-routing/mode — flipping
// Replica 1 immediately flips Replica 2's routing status and live dispatch!
func TestP0RedTeam_FleetWideRedisOSSRoutingModeFlip(t *testing.T) {
	mr := miniredis.RunT(t)
	rc1, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc1.Close() })
	rc2, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc2.Close() })

	const (
		adminTok = "fleet-admin-tok"
		seatKey  = "sk-agentcc-fleet-seat-1"
	)

	makeReplica := func(rc *redisstate.Client) (*Server, *mockBundleProvider, *mockBundleProvider) {
		cfg := config.DefaultConfig()
		cfg.Auth.Enabled = true
		cfg.Admin.Token = adminTok
		cfg.Auth.Keys = []config.AuthKeyConfig{
			{
				Name: "fleet-seat", Key: seatKey, KeyType: "byok",
				Metadata: map[string]string{
					"org_id": "org-fleet", "user_id": "u-1", "bundle_seat_user_id": "u-1", "bundle_tier": "tier_b",
				},
			},
		}
		cfg.Routing.OSSBundle = config.OSSBundleConfig{
			Enabled:             true,
			Mode:                "serverless",
			PromoCampaignCapUSD: 10000,
			TasteCampaignCapUSD: 2000,
			TasteDailyCapUSD:    100,
			Tiers:               testBundleTierConfigs(),
			DedicatedTargets: map[string][]config.OSSTargetConfig{
				"glm-5.3-flash": {{Provider: "sglang_flash", Priority: 1, MaxConcurrent: 4, SaturationRatio: 0.8, ZDRVerified: true}},
			},
			ServerlessTargets: map[string][]config.OSSTargetConfig{
				"glm-5.3-flash": {{Provider: "parasail", Priority: 2, ZDRVerified: true}},
			},
		}
		reg, err := providers.NewRegistry(cfg)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = reg.Close() })
		sglang := &mockBundleProvider{id: "sglang_flash", providerType: "sglang_dedicated"}
		parasail := &mockBundleProvider{id: "parasail", providerType: "parasail"}
		reg.RegisterProvider("parasail", parasail, []string{"glm-5.3-flash"})
		reg.RegisterProvider("sglang_flash", sglang, []string{"glm-5.3-flash"})

		srv := New(cfg, "", reg, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, nil, nil, nil, nil, rc)
		t.Cleanup(func() { _ = srv.Shutdown(context.Background()) })
		return srv, sglang, parasail
	}

	srv1, _, _ := makeReplica(rc1)
	srv2, sglang2, parasail2 := makeReplica(rc2)

	// Initially serverless on Replica 2 -> hits parasail (NOT sglang).
	reqInit := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		strings.NewReader(`{"model":"glm-5.3-flash","max_tokens":128,"messages":[{"role":"user","content":"init"}]}`))
	reqInit.Header.Set("Authorization", "Bearer "+seatKey)
	recInit := httptest.NewRecorder()
	srv2.httpServer.Handler.ServeHTTP(recInit, reqInit)
	if recInit.Code != http.StatusOK || parasail2.hits.Load() != 1 || sglang2.hits.Load() != 0 {
		t.Fatalf("replica 2 initial serverless dispatch wrong: code=%d parasail=%d sglang=%d",
			recInit.Code, parasail2.hits.Load(), sglang2.hits.Load())
	}

	// Flip Replica 1 to hybrid via POST /-/oss-routing/mode.
	flipReq := httptest.NewRequest(http.MethodPost, "/-/oss-routing/mode",
		strings.NewReader(`{"mode":"hybrid","reason":"fleet_cutover"}`))
	flipReq.Header.Set("Authorization", "Bearer "+adminTok)
	flipRec := httptest.NewRecorder()
	srv1.adminRouter.ServeHTTP(flipRec, flipReq)
	if flipRec.Code != http.StatusOK {
		t.Fatalf("replica 1 mode flip failed: %d %s", flipRec.Code, flipRec.Body.String())
	}

	// Replica 2 GET /-/oss-routing/status MUST immediately show hybrid!
	statusReq := httptest.NewRequest(http.MethodGet, "/-/oss-routing/status", nil)
	statusReq.Header.Set("Authorization", "Bearer "+adminTok)
	statusRec := httptest.NewRecorder()
	srv2.adminRouter.ServeHTTP(statusRec, statusReq)
	if statusRec.Code != http.StatusOK || !strings.Contains(statusRec.Body.String(), `"mode":"hybrid"`) {
		t.Fatalf("replica 2 did not observe fleet hybrid mode: %d %s", statusRec.Code, statusRec.Body.String())
	}

	// Replica 2 live dispatch MUST immediately route to dedicated sglang_flash!
	reqHyb := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		strings.NewReader(`{"model":"glm-5.3-flash","max_tokens":128,"messages":[{"role":"user","content":"hybrid"}]}`))
	reqHyb.Header.Set("Authorization", "Bearer "+seatKey)
	recHyb := httptest.NewRecorder()
	srv2.httpServer.Handler.ServeHTTP(recHyb, reqHyb)
	if recHyb.Code != http.StatusOK || sglang2.hits.Load() != 1 {
		t.Fatalf("replica 2 did not dispatch to dedicated sglang in fleet hybrid mode: code=%d sglang=%d body=%s",
			recHyb.Code, sglang2.hits.Load(), recHyb.Body.String())
	}

	// Flip Replica 2 back to serverless -> Replica 1 immediately sees serverless!
	flipBack := httptest.NewRequest(http.MethodPost, "/-/oss-routing/mode",
		strings.NewReader(`{"mode":"serverless","reason":"fleet_rollback"}`))
	flipBack.Header.Set("Authorization", "Bearer "+adminTok)
	flipBackRec := httptest.NewRecorder()
	srv2.adminRouter.ServeHTTP(flipBackRec, flipBack)
	if flipBackRec.Code != http.StatusOK {
		t.Fatalf("replica 2 rollback flip failed: %d %s", flipBackRec.Code, flipBackRec.Body.String())
	}
	status1Req := httptest.NewRequest(http.MethodGet, "/-/oss-routing/status", nil)
	status1Req.Header.Set("Authorization", "Bearer "+adminTok)
	status1Rec := httptest.NewRecorder()
	srv1.adminRouter.ServeHTTP(status1Rec, status1Req)
	if status1Rec.Code != http.StatusOK || !strings.Contains(status1Rec.Body.String(), `"mode":"serverless"`) {
		t.Fatalf("replica 1 did not observe fleet rollback to serverless: %d %s", status1Rec.Code, status1Rec.Body.String())
	}
}

// 12. P0 Red-Team: Zero WeeklyCOGSCapUSD WITHOUT explicit
// WeeklyCOGSUncapped=true MUST fail closed (never silently uncapped), AND a promo
// request WITHOUT promo_expires_at MUST fail closed with 403 promo_expired!
func TestP0RedTeam_GateAudit_ZeroWeeklyCOGSFailClosedAndPromoNoExpiryFailClosed(t *testing.T) {
	rh := newRedteamHarness(t, true)
	cur := time.Date(2026, 1, 5, 12, 0, 0, 0, time.UTC)
	rh.mr.SetTime(cur)
	rh.quotaStore = redisstate.NewBundleQuotaStore(rh.redisClient, "", redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	})
	rh.handlers.SetBundleQuotaStore(rh.quotaStore)

	// P0-1: Tier with WeeklyCOGSCapUSD == 0 and WeeklyCOGSUncapped == false MUST fail closed!
	tiers := testBundleTierConfigs()
	tierB := tiers["tier_b"]
	tierB.WeeklyCOGSCapUSD = 0
	tierB.WeeklyCOGSUncapped = false
	tiers["tier_b"] = tierB
	rh.handlers.SetBundlePolicyRegistry(buildBundlePolicyRegistry(config.OSSBundleConfig{Tiers: tiers}))
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:    "org-cogs:u1",
			OrgID:      "org-cogs",
			UserID:     "u1",
			Tier:       testTierB,
			AuthMethod: "static_api_key",
		}, true
	})
	recZeroCOGS := rh.postChat(`{"model":"glm-5.3","max_tokens":128,"messages":[{"role":"user","content":"zero cogs"}]}`, nil)
	if recZeroCOGS.Code != http.StatusTooManyRequests || !strings.Contains(recZeroCOGS.Body.String(), "window_weekly_exhausted") {
		t.Fatalf("WeeklyCOGSCapUSD=0 without WeeklyCOGSUncapped=true MUST fail closed 429 window_weekly_exhausted, got %d: %s",
			recZeroCOGS.Code, recZeroCOGS.Body.String())
	}

	// P0-2: Promo admission WITHOUT promo_expires_at MUST fail closed 403 promo_expired!
	rh.handlers.SetBundlePolicyRegistry(buildBundlePolicyRegistry(config.OSSBundleConfig{Tiers: testBundleTierConfigs()}))
	rh.handlers.SetBundlePromoExpiresAt("")
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:        "org-noexp:u1",
			OrgID:          "org-noexp",
			UserID:         "u1",
			Tier:           testTierB,
			IsPromo:        true,
			PromoExpiresAt: "",
			AuthMethod:     "tui_jwt",
			Surface:        "omega_tui",
			Interactive:    true,
			ClientIP:       "73.162.10.5",
		}, true
	})
	recNoExp := rh.postChat(`{"model":"glm-5.3","max_tokens":128,"messages":[{"role":"user","content":"no exp"}]}`, nil)
	if recNoExp.Code != http.StatusForbidden || !strings.Contains(recNoExp.Body.String(), "promo_expired") {
		t.Fatalf("promo without promo_expires_at MUST fail closed 403 promo_expired, got %d: %s", recNoExp.Code, recNoExp.Body.String())
	}
	if rh.ossProv.hits.Load() != 0 {
		t.Fatalf("fail-closed requests reached upstream: hits=%d", rh.ossProv.hits.Load())
	}
}

// 13. P0 Red-Team: x-agentcc-async refused on bundle-funded
// requests (no early concurrency release), AND fallback/routing cannot switch a
// bundle-funded request to a different model (neither OSS nor all_models_bundle).
func TestP0RedTeam_GateAudit_AsyncRefusedAndFallbackModelPinning(t *testing.T) {
	rh := newRedteamHarness(t, true)
	cur := time.Date(2026, 1, 5, 12, 0, 0, 0, time.UTC)
	rh.mr.SetTime(cur)
	rh.quotaStore = redisstate.NewBundleQuotaStore(rh.redisClient, "", redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	})
	rh.handlers.SetBundleQuotaStore(rh.quotaStore)
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:        "org-pin:u1",
			OrgID:          "org-pin",
			UserID:         "u1",
			Tier:           testTierC,
			AuthMethod:     "static_api_key",
			AccountAgeDays: 30,
		}, true
	})

	// P0-5: x-agentcc-async: true MUST be refused 400 bundle_async_not_supported with ZERO hold/upstream hit.
	recAsync := rh.postChat(`{"model":"glm-5.3","max_tokens":128,"messages":[{"role":"user","content":"async"}]}`,
		map[string]string{"x-agentcc-async": "true"})
	if recAsync.Code != http.StatusBadRequest || !strings.Contains(recAsync.Body.String(), "bundle_async_not_supported") {
		t.Fatalf("x-agentcc-async on bundle request MUST fail 400 bundle_async_not_supported, got %d: %s",
			recAsync.Code, recAsync.Body.String())
	}
	if rh.ossProv.hits.Load() != 0 {
		t.Fatalf("refused async request reached upstream: hits=%d", rh.ossProv.hits.Load())
	}

	// P0-6: Caller `models`/`fallbacks` array on bundle-funded request is stripped,
	// and admitFallbackHop refuses switching from admitted model to ANY other model
	// (including claude-fable-5 or o3-mini under all_models_bundle!).
	rcHop := models.AcquireRequestContext()
	defer rcHop.Release()
	rcHop.Model = "claude-opus-5.5"
	rcHop.SetMetadata(metaBundleFundingSource, redisstate.FundingAllModelsBundle)
	rcHop.SetMetadata(metaBundleModel, "claude-opus-5.5")
	if rh.handlers.admitFallbackHop(rcHop, nil, "anthropic", "claude-fable-5") {
		t.Fatal("all_models_bundle MUST refuse fallback hop from claude-opus-5.5 to claude-fable-5")
	}
	if rh.handlers.admitFallbackHop(rcHop, nil, "openai", "o3-mini") {
		t.Fatal("all_models_bundle MUST refuse fallback hop from claude-opus-5.5 to non-bundle o3-mini")
	}
	if _, _, err := rh.handlers.resolveProviderFor(context.Background(), rcHop, nil, nil, "claude-fable-5"); err == nil {
		t.Fatal("resolveProviderFor MUST refuse rerouting bundle-funded claude-opus-5.5 request to claude-fable-5")
	}
	// Caller models:[glm-5.3, claude-opus-5.5] when glm-5.3 fails MUST NOT fall back to claude-opus-5.5!
	rh.ossProv.chatFn = func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		return nil, models.ErrUpstreamProvider(http.StatusServiceUnavailable, "oss down")
	}
	recFb := rh.postChat(`{"model":"glm-5.3","models":["glm-5.3","claude-opus-5.5"],"max_tokens":128,"messages":[{"role":"user","content":"fb"}]}`, nil)
	if recFb.Code == http.StatusOK || rh.claudeProv.hits.Load() != 0 {
		t.Fatalf("bundle-funded request switched models via caller models[] fallback! code=%d claudeHits=%d body=%s",
			recFb.Code, rh.claudeProv.hits.Load(), recFb.Body.String())
	}
}

// 14. P0 Red-Team:
// - /v1/responses function_call_output.output & computer_call_output.output multimodal blocked on promo
// - ZDR / bundle requests bypass cache plugin read & write (zero prompt/response caching)
// - Forged bundle_auth_method=tui_jwt in key metadata NEVER grants tui_jwt authMethod
// - bundle_only keys blocked on non-/v1 wallet surfaces (/mcp, /a2a)
func TestP0RedTeam_GateAudit_ResponsesOutputMultimodalZDRCacheAndNonV1Guard(t *testing.T) {
	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc.Close() })
	cur := time.Date(2028, 3, 5, 12, 0, 0, 0, time.UTC)
	mr.SetTime(cur)

	const (
		tasteKey       = "sk-agentcc-taste-forged-tui"
		paidBundleOnly = "sk-agentcc-paid-bundle-only-zdr"
	)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.MCP.Enabled = true
	cfg.A2A.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name: "forged-tui-meta-on-static-key", Key: tasteKey, KeyType: "byok",
			Metadata: map[string]string{
				"org_id": "org-mm", "user_id": "u-forged", "bundle_seat_user_id": "u-forged",
				"bundle_tier": "tier_b", "bundle_promo": "true", "bundle_promo_expires_at": "2028-03-16T00:00:00Z",
				"bundle_auth_method": "tui_jwt", // MUST BE IGNORED on static API key!
			},
		},
		{
			Name: "paid-bundle-only", Key: paidBundleOnly, KeyType: "byok",
			Metadata: map[string]string{
				"org_id": "org-mm", "user_id": "u-paid", "bundle_seat_user_id": "u-paid",
				"bundle_tier": "tier_b", "billing_mode": "bundle_only",
			},
		},
	}
	cfg.Routing.OSSBundle = config.OSSBundleConfig{
		Enabled: true, Mode: "serverless", TUIJWTSecret: "strong-p0-audit-tui-jwt-secret-32b",
		PromoCampaignCapUSD: 10000, TasteCampaignCapUSD: 2000, TasteDailyCapUSD: 100,
		PromoExpiresAt: "2028-03-16T00:00:00Z",
		Tiers:          testBundleTierConfigs(),
		ServerlessTargets: map[string][]config.OSSTargetConfig{
			"glm-5.3":       {{Provider: "parasail", Priority: 1, ZDRVerified: true}},
			"glm-5.3-flash": {{Provider: "parasail", Priority: 1, ZDRVerified: true}},
		},
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = reg.Close() })
	ossProv := &mockOSSResponsesProvider{mockBundleProvider: mockBundleProvider{id: "parasail", providerType: "parasail"}}
	reg.RegisterProvider("parasail", ossProv, []string{"glm-5.3", "glm-5.3-flash"})

	memCache := cache.NewStore(100)
	cachePlug := cacheplugin.NewFromStore(memCache, 5*time.Minute)
	ks := auth.NewKeyStore(cfg.Auth)
	engine := pipeline.NewEngine(authplugin.New(ks, true), cachePlug)
	srv := New(cfg, "", reg, engine, ks, nil, nil, nil, nil, nil, nil, rc)
	t.Cleanup(func() { _ = srv.Shutdown(context.Background()) })
	srv.SetBundleQuotaStore(redisstate.NewBundleQuotaStore(rc, cfg.Redis.Prefix, redisstate.BundleQuotaConfig{
		PromoCapMicros: 10_000_000_000, TasteCapMicros: 2_000_000_000, TasteDailyCapMicros: 100_000_000,
		Now: func() time.Time { return cur },
	}))

	// P1-A: Static key with forged bundle_auth_method=tui_jwt MUST still be blocked on promo!
	forgedReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		strings.NewReader(`{"model":"glm-5.3","max_tokens":128,"messages":[{"role":"user","content":"forged"}]}`))
	forgedReq.Header.Set("Authorization", "Bearer "+tasteKey)
	forgedRec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(forgedRec, forgedReq)
	if forgedRec.Code != http.StatusForbidden || !strings.Contains(forgedRec.Body.String(), "static_key_not_allowed_on_promo") {
		t.Fatalf("forged bundle_auth_method=tui_jwt in key metadata MUST NOT bypass static_key_not_allowed_on_promo: %d %s",
			forgedRec.Code, forgedRec.Body.String())
	}

	// P0-7: /v1/responses function_call_output.output & computer_call_output.output MUST be blocked on promo TUI JWT!
	promoJWT := signTestTUIJWT(t, cfg.Routing.OSSBundle.TUIJWTSecret, map[string]any{
		"sub": "u-promo", "org_id": "org-mm", "user_id": "u-promo",
		"bundle_tier": "tier_b", "bundle_promo": true, "promo_expires_at": "2028-03-16T00:00:00Z",
		"fam": "fam-promo-mm-1", "exp": cur.Add(time.Hour).Unix(),
	})
	for _, tc := range []struct {
		name string
		body string
	}{
		{
			"function_call_output_image",
			`{"model":"glm-5.3","max_output_tokens":128,"input":[{"type":"function_call_output","call_id":"c1","output":[{"type":"input_image","image_url":"data:image/png;base64,AAAA"}]}]}`,
		},
		{
			"computer_call_output_screenshot",
			`{"model":"glm-5.3","max_output_tokens":128,"input":[{"type":"computer_call_output","call_id":"c2","output":{"type":"computer_screenshot","image_url":"data:image/png;base64,BBBB"}}]}`,
		},
	} {
		req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(tc.body))
		req.Header.Set("Authorization", "Bearer "+promoJWT)
		req.Header.Set("Content-Type", "application/json")
		req.RemoteAddr = "73.162.10.5:12345"
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "bundle_multimodal_not_allowed") {
			t.Fatalf("%s on promo /v1/responses MUST fail 400 bundle_multimodal_not_allowed, got %d: %s",
				tc.name, rec.Code, rec.Body.String())
		}
	}

	// P0-8: ZDR bundle chat requests MUST NEVER read from or write to cache.Plugin!
	for i := 0; i < 2; i++ {
		zdrReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
			strings.NewReader(`{"model":"glm-5.3","max_tokens":128,"messages":[{"role":"user","content":"TOP SECRET ZDR PROMPT"}]}`))
		zdrReq.Header.Set("Authorization", "Bearer "+paidBundleOnly)
		zdrRec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(zdrRec, zdrReq)
		if zdrRec.Code != http.StatusOK {
			t.Fatalf("ZDR bundle chat %d failed: %d %s", i, zdrRec.Code, zdrRec.Body.String())
		}
	}
	if ossProv.hits.Load() != 2 {
		t.Fatalf("ZDR bundle request was served from cache instead of bypassing cache! upstream hits=%d want 2", ossProv.hits.Load())
	}
	if memCache.Len() != 0 {
		t.Fatalf("ZDR VIOLATION! cache.Store retained %d entries for ZDR bundle request", memCache.Len())
	}

	// P1-F: bundle_only key MUST be refused 403 bundle_endpoint_excluded on /mcp and /a2a!
	for _, ep := range []string{"/mcp", "/a2a"} {
		req := httptest.NewRequest(http.MethodPost, ep, strings.NewReader(`{}`))
		req.Header.Set("Authorization", "Bearer "+paidBundleOnly)
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		if rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "bundle_endpoint_excluded") {
			t.Fatalf("bundle_only key on %s MUST fail 403 bundle_endpoint_excluded, got %d: %s", ep, rec.Code, rec.Body.String())
		}
	}
}

// 15. P0 Launch Red-Team (#112 N3 & N7):
//   - N7: Existing production static API keys & bundle_then_wallet static keys MUST NOT
//     be bricked with 403 when a user's tier disallows static keys (promo or taste);
//     they fall through cleanly to normal wallet/BYOK routing!
//   - N7: bundle_only (and unset default) static API keys on promo/taste STILL fail closed 403!
//   - N3: verifyTUIJWT accepts both promo_expires_at and bundle_promo_expires_at fallback claims!
//   - #19: KeyStore.BundleSeatMetadata ranks tiers via config-driven SetBundleTierRanker!
func TestP0RedTeam_N7_StaticKeyNoBrickFallbackAndTUIJWTClaimCompat(t *testing.T) {
	rh := newRedteamHarness(t, false)
	cur := time.Date(2028, 6, 5, 12, 0, 0, 0, time.UTC)
	rh.mr.SetTime(cur)
	rh.quotaStore = redisstate.NewBundleQuotaStore(rh.redisClient, "", redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	})
	rh.handlers.SetBundleQuotaStore(rh.quotaStore)

	bmBundleOnly, _ := keyscope.ParseBillingMode(map[string]string{keyscope.MetaBillingMode: keyscope.BillingModeBundleOnly})
	bmWalletFallback, _ := keyscope.ParseBillingMode(map[string]string{keyscope.MetaBillingMode: keyscope.BillingModeBundleThenWallet})

	// 1. bundle_only static key on promo MUST still return 403 static_key_not_allowed_on_promo (0 upstream hits).
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:        "org-n7:u-only",
			OrgID:          "org-n7",
			UserID:         "u-only",
			Tier:           testTierB,
			IsPromo:        true,
			PromoExpiresAt: "2028-06-15T00:00:00Z",
			AuthMethod:     "static_api_key",
			BillingMode:    bmBundleOnly,
			BillingModeSet: true,
			ClientIP:       "73.162.10.5",
		}, true
	})
	recOnly := rh.postChat(`{"model":"glm-5.3","max_tokens":128,"messages":[{"role":"user","content":"blocked"}]}`, nil)
	if recOnly.Code != http.StatusForbidden || !strings.Contains(recOnly.Body.String(), "static_key_not_allowed_on_promo") {
		t.Fatalf("bundle_only static key on promo MUST fail 403 static_key_not_allowed_on_promo, got %d: %s", recOnly.Code, recOnly.Body.String())
	}
	if rh.ossProv.hits.Load() != 0 {
		t.Fatalf("bundle_only refused request reached upstream: hits=%d", rh.ossProv.hits.Load())
	}

	// 2. bundle_then_wallet static key on promo (and taste) MUST fall through cleanly to normal wallet/BYOK (200 OK, NOT bundle-funded)!
	for _, tc := range []struct {
		name  string
		tier  catalog.BundleTier
		promo bool
	}{
		{"promo_wallet_fallback", testTierB, true},
		{"taste_wallet_fallback", testTierFreeTaste, false},
	} {
		rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
			return BundleEntitlement{
				Subject:        "org-n7:" + tc.name,
				OrgID:          "org-n7",
				UserID:         tc.name,
				Tier:           tc.tier,
				IsPromo:        tc.promo,
				PromoExpiresAt: "2028-06-15T00:00:00Z",
				AuthMethod:     "static_api_key",
				BillingMode:    bmWalletFallback,
				BillingModeSet: true,
				ClientIP:       "73.162.10.5",
			}, true
		})
		recFallback := rh.postChat(`{"model":"glm-5.3","max_tokens":128,"messages":[{"role":"user","content":"wallet ok"}]}`, nil)
		if recFallback.Code != http.StatusOK {
			t.Fatalf("%s: bundle_then_wallet static key MUST NOT be bricked with 403, got %d: %s", tc.name, recFallback.Code, recFallback.Body.String())
		}
		if gotFunding := recFallback.Header().Get("X-Omega-Bundle-Funding"); gotFunding != "" {
			t.Fatalf("%s: fell-through wallet/BYOK request must not set bundle funding header, got %q", tc.name, gotFunding)
		}
	}

	// 3. Legacy production static key with NO bundle entitlement passes through untouched (200 OK).
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{}, false
	})
	recLegacy := rh.postChat(`{"model":"glm-5.3","max_tokens":128,"messages":[{"role":"user","content":"legacy ok"}]}`, nil)
	if recLegacy.Code != http.StatusOK {
		t.Fatalf("legacy static key failed: %d %s", recLegacy.Code, recLegacy.Body.String())
	}

	// 4. N3: verifyTUIJWT accepts both promo_expires_at and bundle_promo_expires_at fallback claims.
	secret := "strong-n3-compat-secret-at-least-32b"
	tokFallback := signTestTUIJWT(t, secret, map[string]any{
		"sub":                     "u-n3",
		"org_id":                  "org-n3",
		"user_id":                 "u-n3",
		"bundle_tier":             "tier_b",
		"bundle_promo":            true,
		"bundle_promo_expires_at": "2028-06-15T00:00:00Z",
		"fam":                     "fam-n3-compat-1",
		"exp":                     cur.Add(15 * time.Minute).Unix(),
	})
	reqJWT := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	reqJWT.Header.Set("Authorization", "Bearer "+tokFallback)
	ent, ok := verifyTUIJWT(reqJWT, secret, cur)
	if !ok || ent.PromoExpiresAt != "2028-06-15T00:00:00Z" || ent.AuthMethod != "tui_jwt" || !ent.IsPromo {
		t.Fatalf("verifyTUIJWT bundle_promo_expires_at fallback failed: ok=%v ent=%+v", ok, ent)
	}

	// 5. #19: KeyStore.BundleSeatMetadata uses config-driven SetBundleTierRanker cleanly.
	ks := auth.NewKeyStore(config.AuthConfig{
		Enabled: true,
		Keys: []config.AuthKeyConfig{
			{
				Name: "low", Key: "sk-low-rank-key-1", KeyType: "byok",
				Metadata: map[string]string{"org_id": "org-rk", "user_id": "u-rk", "bundle_tier": "custom_alpha"},
			},
			{
				Name: "high", Key: "sk-high-rank-key-2", KeyType: "byok",
				Metadata: map[string]string{"org_id": "org-rk", "user_id": "u-rk", "bundle_tier": "custom_omega"},
			},
		},
	})
	ks.SetBundleTierRanker(func(tier string) int {
		if tier == "custom_omega" {
			return 99
		}
		return 10
	})
	gotMD := ks.BundleSeatMetadata("org-rk", "u-rk")
	if gotMD["bundle_tier"] != "custom_omega" {
		t.Fatalf("BundleSeatMetadata did not honor config-driven SetBundleTierRanker: %+v", gotMD)
	}
}

// 16. P0 Launch Red-Team (#126 Items 1 & 2):
//   - Verified HS256 TUI JWTs admitted on GET /v1/key (returning safe non-secret
//     principal + bundle tier/subject/expiry metadata, never leaking secrets or fam)
//     and GET /v1/models (returning strictly tier-allowed bundle models).
//   - Immediate TUI token family revocation ("fam" claim -> POST /-/bundle/revoke
//     {"family_id", "ttl_seconds", "revoked"}) rejects active unexpired JWTs with
//     401 tui_session_revoked across ALL 6 admitted TUI routes, isolates sibling
//     families, supports un-revocation, and fails closed 503 when Redis is down.
func TestP0RedTeam_TUIJWTKeyModelsAndInstantFamilyRevocation(t *testing.T) {
	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc.Close() })
	cur := time.Date(2028, 6, 5, 12, 0, 0, 0, time.UTC)
	mr.SetTime(cur)

	const (
		adminTok  = "admin-secret-fam-revoke-test-32b"
		tuiSecret = "strong-tui-jwt-secret-for-fam-32b"
	)
	cfg := config.DefaultConfig()
	cfg.Admin.Token = adminTok
	cfg.Auth.Enabled = true
	cfg.Routing.OSSBundle = config.OSSBundleConfig{
		Enabled:             true,
		Mode:                "serverless",
		TUIJWTSecret:        tuiSecret,
		PromoCampaignCapUSD: 10000,
		TasteCampaignCapUSD: 2000,
		TasteDailyCapUSD:    100,
		PromoExpiresAt:      "2028-06-30T00:00:00Z",
		Tiers:               testBundleTierConfigs(),
		ServerlessTargets: map[string][]config.OSSTargetConfig{
			"glm-5.3":       {{Provider: "parasail", Priority: 1, ZDRVerified: true}},
			"glm-5.3-flash": {{Provider: "parasail", Priority: 1, ZDRVerified: true}},
		},
	}

	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = reg.Close() })
	ossProv := &mockOSSResponsesProvider{mockBundleProvider: mockBundleProvider{id: "parasail", providerType: "parasail"}}
	reg.RegisterProvider("parasail", ossProv, []string{"glm-5.3", "glm-5.3-flash"})

	ks := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", reg, pipeline.NewEngine(), ks, nil, nil, nil, nil, nil, nil, rc)
	t.Cleanup(func() { _ = srv.Shutdown(context.Background()) })
	srv.SetBundleQuotaStore(redisstate.NewBundleQuotaStore(rc, cfg.Redis.Prefix, redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	}))

	freeJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "u-free", "org_id": "org-tui", "user_id": "u-free",
		"bundle_tier": "tier_free", "fam": "fam-free-1",
		"exp": cur.Add(15 * time.Minute).Unix(),
	})
	tierBJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "u-b", "org_id": "org-tui", "user_id": "u-b",
		"bundle_tier": "tier_b", "bundle_promo": true,
		"promo_expires_at": "2028-06-30T00:00:00Z", "billing_mode": "bundle_only",
		"fam": "fam-b-primary", "exp": cur.Add(15 * time.Minute).Unix(),
	})
	tierBSiblingJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "u-b", "org_id": "org-tui", "user_id": "u-b",
		"bundle_tier": "tier_b", "bundle_promo": true,
		"promo_expires_at": "2028-06-30T00:00:00Z", "billing_mode": "bundle_only",
		"fam": "fam-b-sibling", "exp": cur.Add(15 * time.Minute).Unix(),
	})
	tierCJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "u-c", "org_id": "org-tui", "user_id": "u-c",
		"bundle_tier": "tier_c", "fam": "fam-c-1",
		"exp": cur.Add(15 * time.Minute).Unix(),
	})

	callPublic := func(method, path, jwt, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		if jwt != "" {
			req.Header.Set("Authorization", "Bearer "+jwt)
		}
		if body != "" {
			req.Header.Set("Content-Type", "application/json")
		}
		req.RemoteAddr = "73.162.10.5:44321"
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}

	// 0. Mandatory "fam" claim: validly-signed HS256 TUI JWTs missing "fam" (or with
	//    whitespace/brace-poisoned "fam") MUST fail closed 401 tui_session_invalid across
	//    all admitted TUI routes so no signed TUI JWT can ever bypass family revocation.
	noFamJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "u-b", "org_id": "org-tui", "user_id": "u-b",
		"bundle_tier": "tier_b", "exp": cur.Add(15 * time.Minute).Unix(),
	})
	emptyFamJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "u-b", "org_id": "org-tui", "user_id": "u-b",
		"bundle_tier": "tier_b", "fam": "   ", "exp": cur.Add(15 * time.Minute).Unix(),
	})
	braceFamJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "u-b", "org_id": "org-tui", "user_id": "u-b",
		"bundle_tier": "tier_b", "fam": "fam{bad}", "exp": cur.Add(15 * time.Minute).Unix(),
	})
	for _, badTok := range []string{noFamJWT, emptyFamJWT, braceFamJWT} {
		directReq := httptest.NewRequest(http.MethodGet, "/v1/key", nil)
		directReq.Header.Set("Authorization", "Bearer "+badTok)
		if _, ok := verifyTUIJWT(directReq, tuiSecret, cur); ok {
			t.Fatalf("verifyTUIJWT MUST reject token without valid fam")
		}
		for _, tc := range []struct {
			method string
			path   string
			body   string
		}{
			{http.MethodPost, "/v1/chat/completions", `{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"no-fam"}]}`},
			{http.MethodPost, "/v1/messages", `{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"no-fam"}]}`},
			{http.MethodPost, "/v1/responses", `{"model":"glm-5.3","max_output_tokens":64,"input":"no-fam"}`},
			{http.MethodGet, "/v1/bundle/usage", ""},
			{http.MethodGet, "/v1/key", ""},
			{http.MethodGet, "/v1/models", ""},
		} {
			rec := callPublic(tc.method, tc.path, badTok, tc.body)
			if rec.Code != http.StatusUnauthorized || !strings.Contains(rec.Body.String(), "tui_session_invalid") {
				t.Fatalf("missing/invalid fam on %s %s MUST fail 401 tui_session_invalid, got %d: %s",
					tc.method, tc.path, rec.Code, rec.Body.String())
			}
		}
	}
	if ossProv.hits.Load() != 0 {
		t.Fatalf("missing-fam TUI JWT reached upstream! hits=%d", ossProv.hits.Load())
	}

	// 1. GET /v1/key with verified TUI JWT returns 200 safe non-secret principal + bundle metadata.
	keyRec := callPublic(http.MethodGet, "/v1/key", tierBJWT, "")
	if keyRec.Code != http.StatusOK {
		t.Fatalf("GET /v1/key with TUI JWT failed: %d %s", keyRec.Code, keyRec.Body.String())
	}
	rawKeyResp := keyRec.Body.String()
	if strings.Contains(rawKeyResp, tuiSecret) || strings.Contains(rawKeyResp, "fam-b-primary") {
		t.Fatalf("GET /v1/key leaked secret or token family ID: %s", rawKeyResp)
	}
	var keyPayload struct {
		Object string        `json:"object"`
		Data   callerKeyInfo `json:"data"`
	}
	if err := json.Unmarshal(keyRec.Body.Bytes(), &keyPayload); err != nil {
		t.Fatalf("unmarshal /v1/key: %v", err)
	}
	if keyPayload.Object != "api_key" || keyPayload.Data.KeyType != "tui_jwt" ||
		keyPayload.Data.OrgID != "org-tui" || keyPayload.Data.ExpiresAt == nil ||
		keyPayload.Data.Bundle == nil || keyPayload.Data.Bundle.Tier != "tier_b" ||
		!keyPayload.Data.Bundle.IsPromo || keyPayload.Data.Bundle.Subject != "org-tui:u-b" ||
		keyPayload.Data.Bundle.Surface != redisstate.SurfaceOmegaTUI {
		t.Fatalf("unexpected /v1/key TUI payload: %+v", keyPayload)
	}

	// 2. GET /v1/models returns strictly tier-scoped bundle models (+ auto):
	//    - tier_free: ONLY oss_flash (glm-5.3-flash, deepseek-v4.1-flash) + auto (NO glm-5.3, NO claude-opus-5.5!)
	//    - tier_b:    OSS models + auto (NO claude-opus-5.5!)
	//    - tier_c:    OSS + Frontier (includes claude-opus-5.5!)
	listModelIDs := func(jwt string) map[string]bool {
		rec := callPublic(http.MethodGet, "/v1/models", jwt, "")
		if rec.Code != http.StatusOK {
			t.Fatalf("GET /v1/models failed: %d %s", rec.Code, rec.Body.String())
		}
		var resp models.EnrichedModelListResponse
		if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
			t.Fatalf("unmarshal /v1/models: %v", err)
		}
		out := make(map[string]bool, len(resp.Data))
		for _, m := range resp.Data {
			out[m.ID] = true
		}
		return out
	}
	freeModels := listModelIDs(freeJWT)
	if !freeModels["auto"] || !freeModels["glm-5.3-flash"] || !freeModels["deepseek-v4.1-flash"] ||
		freeModels["glm-5.3"] || freeModels["claude-opus-5.5"] {
		t.Fatalf("tier_free /v1/models leaked non-flash models: %+v", freeModels)
	}
	tierBModels := listModelIDs(tierBJWT)
	if !tierBModels["auto"] || !tierBModels["glm-5.3"] || !tierBModels["glm-5.3-flash"] || tierBModels["claude-opus-5.5"] {
		t.Fatalf("tier_b /v1/models leaked frontier or missed OSS models: %+v", tierBModels)
	}
	tierCModels := listModelIDs(tierCJWT)
	if !tierCModels["auto"] || !tierCModels["glm-5.3"] || !tierCModels["claude-opus-5.5"] {
		t.Fatalf("tier_c /v1/models missing expected OSS/frontier models: %+v", tierCModels)
	}

	// 3. Before revocation, fam-b-primary works on chat + usage.
	if rec := callPublic(http.MethodPost, "/v1/chat/completions", tierBJWT,
		`{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`); rec.Code != http.StatusOK {
		t.Fatalf("pre-revoke chat failed: %d %s", rec.Code, rec.Body.String())
	}
	if rec := callPublic(http.MethodGet, "/v1/bundle/usage", tierBJWT, ""); rec.Code != http.StatusOK {
		t.Fatalf("pre-revoke usage failed: %d %s", rec.Code, rec.Body.String())
	}

	// 4. Unauthorized POST /-/bundle/revoke is refused 401.
	unauthRev := httptest.NewRequest(http.MethodPost, "/-/bundle/revoke",
		strings.NewReader(`{"family_id":"fam-b-primary","ttl_seconds":1200,"revoked":true,"reason":"logout"}`))
	unauthRec := httptest.NewRecorder()
	srv.adminRouter.ServeHTTP(unauthRec, unauthRev)
	if unauthRec.Code != http.StatusUnauthorized {
		t.Fatalf("unauthenticated /-/bundle/revoke must return 401, got %d", unauthRec.Code)
	}

	// 5. Authenticated admin POST /-/bundle/revoke revokes fam-b-primary immediately with 1200s TTL!
	revReq := httptest.NewRequest(http.MethodPost, "/-/bundle/revoke",
		strings.NewReader(`{"family_id":"fam-b-primary","ttl_seconds":1200,"revoked":true,"reason":"refresh_token_reused"}`))
	revReq.Header.Set("Authorization", "Bearer "+adminTok)
	revRec := httptest.NewRecorder()
	srv.adminRouter.ServeHTTP(revRec, revReq)
	if revRec.Code != http.StatusOK {
		t.Fatalf("POST /-/bundle/revoke family_id failed: %d %s", revRec.Code, revRec.Body.String())
	}
	famRedisKey := cfg.Redis.Prefix + redisstate.BundleRevokedTUIFamPrefix + "fam-b-primary"
	if !mr.Exists(famRedisKey) || mr.TTL(famRedisKey) != 1200*time.Second {
		t.Fatalf("expected Redis key %q with 1200s TTL, exists=%v ttl=%v", famRedisKey, mr.Exists(famRedisKey), mr.TTL(famRedisKey))
	}

	// 6. Immediately after revocation, ALL 6 admitted TUI routes reject fam-b-primary with 401 tui_session_revoked
	//    and ZERO upstream provider hits!
	hitsBefore := ossProv.hits.Load()
	for _, tc := range []struct {
		method string
		path   string
		body   string
	}{
		{http.MethodPost, "/v1/chat/completions", `{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"blocked"}]}`},
		{http.MethodPost, "/v1/messages", `{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"blocked"}]}`},
		{http.MethodPost, "/v1/responses", `{"model":"glm-5.3","max_output_tokens":64,"input":"blocked"}`},
		{http.MethodGet, "/v1/bundle/usage", ""},
		{http.MethodGet, "/v1/key", ""},
		{http.MethodGet, "/v1/models", ""},
	} {
		rec := callPublic(tc.method, tc.path, tierBJWT, tc.body)
		if rec.Code != http.StatusUnauthorized || !strings.Contains(rec.Body.String(), "tui_session_revoked") {
			t.Fatalf("revoked fam on %s %s MUST fail 401 tui_session_revoked, got %d: %s",
				tc.method, tc.path, rec.Code, rec.Body.String())
		}
	}
	if ossProv.hits.Load() != hitsBefore {
		t.Fatalf("revoked TUI family reached upstream provider! before=%d after=%d", hitsBefore, ossProv.hits.Load())
	}

	// 7. Sibling TUI family on same seat continues working 200 OK (strict per-family isolation!).
	if rec := callPublic(http.MethodGet, "/v1/key", tierBSiblingJWT, ""); rec.Code != http.StatusOK {
		t.Fatalf("sibling family /v1/key should remain 200 OK, got %d: %s", rec.Code, rec.Body.String())
	}
	if rec := callPublic(http.MethodPost, "/v1/chat/completions", tierBSiblingJWT,
		`{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"sibling ok"}]}`); rec.Code != http.StatusOK {
		t.Fatalf("sibling family chat should remain 200 OK, got %d: %s", rec.Code, rec.Body.String())
	}

	// 8. Un-revoking restores fam-b-primary immediately.
	unrevReq := httptest.NewRequest(http.MethodPost, "/-/bundle/revoke",
		strings.NewReader(`{"family_id":"fam-b-primary","revoked":false,"reason":"ops_restore"}`))
	unrevReq.Header.Set("Authorization", "Bearer "+adminTok)
	unrevRec := httptest.NewRecorder()
	srv.adminRouter.ServeHTTP(unrevRec, unrevReq)
	if unrevRec.Code != http.StatusOK {
		t.Fatalf("un-revoke failed: %d %s", unrevRec.Code, unrevRec.Body.String())
	}
	if rec := callPublic(http.MethodGet, "/v1/key", tierBJWT, ""); rec.Code != http.StatusOK {
		t.Fatalf("restored family /v1/key should succeed 200 OK, got %d: %s", rec.Code, rec.Body.String())
	}

	// 9. Fail-closed on Redis outage: a TUI JWT carrying "fam" MUST NOT be admitted when Redis is down!
	mr.Close()
	for _, tc := range []struct {
		method string
		path   string
		body   string
	}{
		{http.MethodGet, "/v1/key", ""},
		{http.MethodGet, "/v1/models", ""},
		{http.MethodPost, "/v1/chat/completions", `{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"redis down"}]}`},
	} {
		rec := callPublic(tc.method, tc.path, tierBJWT, tc.body)
		if rec.Code != http.StatusServiceUnavailable {
			t.Fatalf("Redis down with fam present on %s %s MUST fail closed 503, got %d: %s",
				tc.method, tc.path, rec.Code, rec.Body.String())
		}
	}
}

func TestP0RedTeam_SprintGuards_DispatchedNoVoid_InactiveTier_ManagedParams_AndZDRResponses(t *testing.T) {
	rh := newRedteamHarness(t, false)
	cur := time.Date(2028, 6, 5, 12, 0, 0, 0, time.UTC)
	rh.mr.SetTime(cur)
	rh.quotaStore = redisstate.NewBundleQuotaStore(rh.redisClient, "", redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	})
	rh.handlers.SetBundleQuotaStore(rh.quotaStore)

	// P1-9: bundle_tier="inactive" MUST fail closed 403 bundle_seat_inactive (even with bundle_then_wallet).
	bmWallet, _ := keyscope.ParseBillingMode(map[string]string{keyscope.MetaBillingMode: keyscope.BillingModeBundleThenWallet})
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:        "org-inact:u1",
			OrgID:          "org-inact",
			UserID:         "u1",
			Tier:           catalog.BundleTier("inactive"),
			AuthMethod:     "static_api_key",
			BillingMode:    bmWallet,
			BillingModeSet: true,
		}, true
	})
	recInact := rh.postChat(`{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"blocked"}]}`, nil)
	if recInact.Code != http.StatusForbidden || !strings.Contains(recInact.Body.String(), "bundle_seat_inactive") {
		t.Fatalf("inactive tier MUST fail 403 bundle_seat_inactive, got %d: %s", recInact.Code, recInact.Body.String())
	}

	// P1-10: Bundle-funded requests MUST reject disallowed managed parameters (plugins/route/transforms/service_tier).
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:    "org-mp:u1",
			OrgID:      "org-mp",
			UserID:     "u1",
			Tier:       testTierB,
			AuthMethod: "static_api_key",
		}, true
	})
	for _, tc := range []struct {
		name string
		body string
	}{
		{"plugins", `{"model":"glm-5.3","max_tokens":64,"plugins":[{"id":"web"}],"messages":[{"role":"user","content":"x"}]}`},
		{"route", `{"model":"glm-5.3","max_tokens":64,"route":"fallback","messages":[{"role":"user","content":"x"}]}`},
		{"transforms", `{"model":"glm-5.3","max_tokens":64,"transforms":["middle-out"],"messages":[{"role":"user","content":"x"}]}`},
		{"service_tier", `{"model":"glm-5.3","max_tokens":64,"service_tier":"priority","messages":[{"role":"user","content":"x"}]}`},
	} {
		rec := rh.postChat(tc.body, nil)
		if rec.Code != http.StatusBadRequest {
			t.Fatalf("P1-10 %s: expected 400 managed param refusal, got %d: %s", tc.name, rec.Code, rec.Body.String())
		}
	}

	// P1-16: ZDR /v1/responses forces store=false on outbound body AND prepareResponseContinuation.
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:    "org-zdr:u1",
			OrgID:      "org-zdr",
			UserID:     "u1",
			Tier:       testTierB,
			AuthMethod: "static_api_key",
		}, true
	})
	rcResp := models.AcquireRequestContext()
	defer rcResp.Release()
	rcResp.Model = "glm-5.3"
	reqResp := httptest.NewRequest(http.MethodPost, "/v1/responses", nil)
	updated, _, apiErr := rh.handlers.admitBundleResponsesRequest(
		context.Background(),
		reqResp,
		rcResp,
		[]byte(`{"model":"glm-5.3","store":true,"input":"hello"}`),
	)
	if apiErr != nil {
		t.Fatalf("admitBundleResponsesRequest failed: %+v", apiErr)
	}
	if !strings.Contains(string(updated), `"store":false`) {
		t.Fatalf("expected outbound /v1/responses body rewritten to store:false, got %s", string(updated))
	}
	cont, contErr := rh.handlers.prepareResponseContinuation(context.Background(), nil, []byte(`{"model":"glm-5.3","store":true,"input":"hello"}`), "org-zdr", true)
	if contErr != nil || cont.store {
		t.Fatalf("prepareResponseContinuation(forceNoStore=true) = (%+v, %+v), want store=false", cont, contErr)
	}
	rcResp.RunFinalizers()

	// P0-3: Dispatched-without-usage bundle request settles at hold instead of voiding.
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:    "org-p03:u1",
			OrgID:      "org-p03",
			UserID:     "u1",
			Tier:       testTierB,
			AuthMethod: "static_api_key",
		}, true
	})
	rcHold := models.AcquireRequestContext()
	defer rcHold.Release()
	rcHold.Model = "glm-5.3"
	reqHold := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	chatReq := &models.ChatCompletionRequest{
		Model:    "glm-5.3",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"cancel after dispatch"`)}},
	}
	if _, bErr := rh.handlers.admitBundleChatRequest(context.Background(), reqHold, rcHold, chatReq); bErr != nil {
		t.Fatalf("admitBundleChatRequest failed: %+v", bErr)
	}
	holdUnits, _ := strconv.ParseInt(rcHold.Metadata[metaBundleHoldUnits], 10, 64)
	if holdUnits <= 0 {
		t.Fatalf("expected positive holdUnits, got %d", holdUnits)
	}
	markBundleDispatchedWithoutUsage(rcHold)
	rcHold.AddError(context.Canceled)
	rcHold.RunFinalizers()
	snap, err := rh.quotaStore.UsageSnapshot(context.Background(), redisstate.BundleUsageQuery{
		Subject:   "org-p03:u1",
		OrgID:     "org-p03",
		PeriodKey: catalog.BundlePeriodKey(cur, false),
		WeekKey:   "week-2028-06-05",
		DayKey:    "2028-06-05",
	})
	if err != nil {
		t.Fatalf("UsageSnapshot failed: %v", err)
	}
	if snap.OSSPoolUsedUnits != holdUnits {
		t.Fatalf("dispatched-without-usage MUST settle at hold (%d), got %d", holdUnits, snap.OSSPoolUsedUnits)
	}

	// P0-3 mid-stream: estimated partial usage on a dispatched-without-usage bundle
	// stream (e.g. callerStoppedStream hiding reasoning tokens) MUST settle at hold,
	// and applyCanonicalStreamUsageOf(cut=true) MUST mark bundle_dispatched_without_usage.
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:    "org-p03-est:u1",
			OrgID:      "org-p03-est",
			UserID:     "u1",
			Tier:       testTierB,
			AuthMethod: "static_api_key",
		}, true
	})
	rcEst := models.AcquireRequestContext()
	defer rcEst.Release()
	rcEst.Model = "glm-5.3"
	reqEst := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	chatEst := &models.ChatCompletionRequest{
		Model:    "glm-5.3",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"mid-stream cancel"`)}},
	}
	if _, bErr := rh.handlers.admitBundleChatRequest(context.Background(), reqEst, rcEst, chatEst); bErr != nil {
		t.Fatalf("admitBundleChatRequest (est) failed: %+v", bErr)
	}
	estHoldUnits, _ := strconv.ParseInt(rcEst.Metadata[metaBundleHoldUnits], 10, 64)
	usageCh := make(chan streamUsage, 1)
	usageCh <- streamUsage{}
	applyCanonicalStreamUsageOf(rcEst, usageCh, "", true)
	if !bundleDispatchedWithoutUsage(rcEst) {
		t.Fatalf("applyCanonicalStreamUsageOf(cut=true) must mark bundle_dispatched_without_usage")
	}
	rcEst.Response = &models.ChatCompletionResponse{
		Model: "glm-5.3",
		Usage: &models.Usage{PromptTokens: 10, CompletionTokens: 1, TotalTokens: 11, Estimated: true},
	}
	rcEst.SetMetadata("usage_estimated", "true")
	rcEst.RunFinalizers()
	snapEst, err := rh.quotaStore.UsageSnapshot(context.Background(), redisstate.BundleUsageQuery{
		Subject:   "org-p03-est:u1",
		OrgID:     "org-p03-est",
		PeriodKey: catalog.BundlePeriodKey(cur, false),
		WeekKey:   "week-2028-06-05",
		DayKey:    "2028-06-05",
	})
	if err != nil {
		t.Fatalf("UsageSnapshot (est) failed: %v", err)
	}
	if snapEst.OSSPoolUsedUnits != estHoldUnits {
		t.Fatalf("estimated mid-stream cancel MUST settle at hold (%d), got %d", estHoldUnits, snapEst.OSSPoolUsedUnits)
	}
}

func TestP0RedTeam_UnifiedAuditPass_NativeAllowlist_Usage_Inactive_Media_SlowClamp_KeyStore(t *testing.T) {
	rh := newRedteamHarness(t, false)
	cur := time.Date(2028, 6, 5, 12, 0, 0, 0, time.UTC)
	rh.mr.SetTime(cur)
	rh.quotaStore = redisstate.NewBundleQuotaStore(rh.redisClient, "", redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	})
	rh.handlers.SetBundleQuotaStore(rh.quotaStore)

	// 1. Native /v1/responses allowlist rejects unpriced fields & hosted tools.
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:    "org-nat:u1",
			OrgID:      "org-nat",
			UserID:     "u1",
			Tier:       testTierB,
			AuthMethod: "static_api_key",
		}, true
	})
	for _, tc := range []struct {
		name     string
		body     string
		wantCode string
	}{
		{"service_tier_priority", `{"model":"glm-5.3","service_tier":"priority","input":"hi"}`, "unsupported_field_for_managed"},
		{"plugins", `{"model":"glm-5.3","plugins":[{"id":"web"}],"input":"hi"}`, "unsupported_field_for_managed"},
		{"transforms", `{"model":"glm-5.3","transforms":["middle-out"],"input":"hi"}`, "unsupported_field_for_managed"},
		{"route", `{"model":"glm-5.3","route":"fallback","input":"hi"}`, "unsupported_field_for_managed"},
		{"provider", `{"model":"glm-5.3","provider":{"order":["x"]},"input":"hi"}`, "unsupported_field_for_managed"},
		{"web_search_options", `{"model":"glm-5.3","web_search_options":{},"input":"hi"}`, "unsupported_field_for_managed"},
		{"tool_web_search", `{"model":"glm-5.3","tools":[{"type":"web_search"}],"input":"hi"}`, "unsupported_tool_for_bundle"},
		{"tool_mcp", `{"model":"glm-5.3","tools":[{"type":"mcp","server_label":"s"}],"input":"hi"}`, "unsupported_tool_for_bundle"},
		{"tool_file_search", `{"model":"glm-5.3","tools":[{"type":"file_search"}],"input":"hi"}`, "unsupported_tool_for_bundle"},
		{"tool_code_interpreter", `{"model":"glm-5.3","tools":[{"type":"code_interpreter"}],"input":"hi"}`, "unsupported_tool_for_bundle"},
		{"unknown_field", `{"model":"glm-5.3","unknown_ext":true,"input":"hi"}`, "unsupported_field_for_managed"},
		{"previous_response_id", `{"model":"glm-5.3","previous_response_id":"resp_1","input":"hi"}`, "unsupported_field_for_managed"},
		{"disallowed_include", `{"model":"glm-5.3","include":["web_search_call.results"],"input":"hi"}`, "unsupported_field_for_managed"},
		{"prompt_cache_retention", `{"model":"glm-5.3","prompt_cache_retention":"24h","input":"hi"}`, "unsupported_field_for_managed"},
	} {
		rc := models.AcquireRequestContext()
		rc.Model = "glm-5.3"
		req := httptest.NewRequest(http.MethodPost, "/v1/responses", nil)
		_, _, apiErr := rh.handlers.admitBundleResponsesRequest(context.Background(), req, rc, []byte(tc.body))
		rc.Release()
		if apiErr == nil || apiErr.Status != http.StatusBadRequest || apiErr.Code != tc.wantCode {
			t.Fatalf("responses %s: got %+v, want 400 %s", tc.name, apiErr, tc.wantCode)
		}
	}
	for _, okBody := range []string{
		`{"model":"glm-5.3","service_tier":"default","tools":[{"type":"function","name":"f"}],"input":"hi"}`,
		`{"model":"glm-5.3","service_tier":"auto","tools":[{"type":"custom","name":"c"}],"include":["reasoning.encrypted_content"],"prompt_cache_key":"pc-1","client_metadata":{"cli":"omega"},"safety_identifier":"u-safe-1","input":"hi"}`,
	} {
		rc := models.AcquireRequestContext()
		rc.Model = "glm-5.3"
		req := httptest.NewRequest(http.MethodPost, "/v1/responses", nil)
		_, _, apiErr := rh.handlers.admitBundleResponsesRequest(context.Background(), req, rc, []byte(okBody))
		rc.RunFinalizers()
		rc.Release()
		if apiErr != nil {
			t.Fatalf("responses allowed body %s rejected: %+v", okBody, apiErr)
		}
	}

	// 2. Native /v1/messages strict allowlist rejects non-default service_tier, server-side tools,
	// unknown top-level keys (mcp_servers/container), and disallowed anthropic-beta tokens.
	for _, tc := range []struct {
		name     string
		body     string
		beta     string
		wantCode string
	}{
		{"service_tier_priority", `{"model":"glm-5.3","service_tier":"priority","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`, "", "unsupported_field_for_managed"},
		{"server_tool", `{"model":"glm-5.3","max_tokens":64,"tools":[{"type":"web_search_20250305","name":"web_search"}],"messages":[{"role":"user","content":"hi"}]}`, "", "unsupported_tool_for_bundle"},
		{"mcp_servers", `{"model":"glm-5.3","max_tokens":64,"mcp_servers":[{"type":"url","url":"https://x.test"}],"messages":[{"role":"user","content":"hi"}]}`, "", "unsupported_field_for_managed"},
		{"container", `{"model":"glm-5.3","max_tokens":64,"container":{"id":"c1"},"messages":[{"role":"user","content":"hi"}]}`, "", "unsupported_field_for_managed"},
		{"beta_web_search", `{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`, "web-search-2025-03-05", "unsupported_field_for_managed"},
		{"beta_fast_mode", `{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`, "fast-mode-2026-01-01", "unsupported_field_for_managed"},
		{"beta_context_1m", `{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`, "context-1m-2025-08-07", "unsupported_field_for_managed"},
	} {
		rc := models.AcquireRequestContext()
		rc.Model = "glm-5.3"
		req := httptest.NewRequest(http.MethodPost, "/v1/messages", nil)
		if tc.beta != "" {
			req.Header.Set("anthropic-beta", tc.beta)
		}
		_, _, apiErr := rh.handlers.admitBundleAnthropicRequest(context.Background(), req, rc, []byte(tc.body))
		rc.Release()
		if apiErr == nil || apiErr.Status != http.StatusBadRequest || apiErr.Code != tc.wantCode {
			t.Fatalf("anthropic %s: got %+v, want 400 %s", tc.name, apiErr, tc.wantCode)
		}
	}
	rcAnthOK := models.AcquireRequestContext()
	rcAnthOK.Model = "glm-5.3"
	reqAnthOK := httptest.NewRequest(http.MethodPost, "/v1/messages", nil)
	reqAnthOK.Header.Set("anthropic-beta", "claude-code-20250219,prompt-caching-2024-07-31")
	if _, _, apiErr := rh.handlers.admitBundleAnthropicRequest(
		context.Background(),
		reqAnthOK,
		rcAnthOK,
		[]byte(`{"model":"glm-5.3","service_tier":"standard_only","max_tokens":64,"context_management":{"edits":[]},"cache_control":{"type":"ephemeral"},"tools":[{"name":"local"},{"type":"custom","name":"c"}],"messages":[{"role":"user","content":"hi"}]}`),
	); apiErr != nil {
		t.Fatalf("anthropic allowed body rejected: %+v", apiErr)
	}
	rcAnthOK.RunFinalizers()
	rcAnthOK.Release()

	// 2b. /v1/chat/completions allows prompt_cache_key (and safety_identifier) under managed allowlist.
	if recChatPC := rh.postChat(`{"model":"glm-5.3","max_tokens":64,"prompt_cache_key":"pc-chat-1","safety_identifier":"u-safe-1","messages":[{"role":"user","content":"hi"}]}`, nil); recChatPC.Code != http.StatusOK {
		t.Fatalf("chat prompt_cache_key rejected: %d %s", recChatPC.Code, recChatPC.Body.String())
	}

	// 3. Dispatched-without-usage settles at hold even WITHOUT usage_estimated="true",
	// and applyAnthropicStreamUsage marks unfinished stream with outputChars==0.
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:    "org-disp-noest:u1",
			OrgID:      "org-disp-noest",
			UserID:     "u1",
			Tier:       testTierB,
			AuthMethod: "static_api_key",
		}, true
	})
	rcDisp := models.AcquireRequestContext()
	defer rcDisp.Release()
	rcDisp.Model = "glm-5.3"
	if _, bErr := rh.handlers.admitBundleChatRequest(
		context.Background(),
		httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil),
		rcDisp,
		&models.ChatCompletionRequest{
			Model:    "glm-5.3",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"anthropic unfinished"`)}},
		},
	); bErr != nil {
		t.Fatalf("admitBundleChatRequest (disp) failed: %+v", bErr)
	}
	dispHoldUnits, _ := strconv.ParseInt(rcDisp.Metadata[metaBundleHoldUnits], 10, 64)
	var scanner anthropicfmt.StreamUsageScanner
	scanner.Observe([]byte(`{"type":"message_start","message":{"model":"glm-5.3","usage":{"input_tokens":12,"output_tokens":1}}}`))
	applyAnthropicStreamUsage(rcDisp, &scanner, 0)
	if !bundleDispatchedWithoutUsage(rcDisp) {
		t.Fatalf("applyAnthropicStreamUsage with !Finished() and outputChars==0 must mark bundle_dispatched_without_usage")
	}
	if rcDisp.Metadata["usage_estimated"] == "true" {
		t.Fatalf("expected usage_estimated unset for outputChars==0 message_start case")
	}
	rcDisp.RunFinalizers()
	snapDisp, err := rh.quotaStore.UsageSnapshot(context.Background(), redisstate.BundleUsageQuery{
		Subject:   "org-disp-noest:u1",
		OrgID:     "org-disp-noest",
		PeriodKey: catalog.BundlePeriodKey(cur, false),
		WeekKey:   "week-2028-06-05",
		DayKey:    "2028-06-05",
	})
	if err != nil {
		t.Fatalf("UsageSnapshot (disp) failed: %v", err)
	}
	if snapDisp.OSSPoolUsedUnits != dispHoldUnits {
		t.Fatalf("dispatched-without-usage without usage_estimated MUST settle at hold (%d), got %d", dispHoldUnits, snapDisp.OSSPoolUsedUnits)
	}

	// 4. Inactive tier returns 403 bundle_seat_inactive on non-chat AND /v1/messages & /v1/responses even with bundle_then_wallet.
	bmWallet, _ := keyscope.ParseBillingMode(map[string]string{keyscope.MetaBillingMode: keyscope.BillingModeBundleThenWallet})
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:        "org-inact2:u1",
			OrgID:          "org-inact2",
			UserID:         "u1",
			Tier:           catalog.BundleTier("inactive"),
			AuthMethod:     "static_api_key",
			BillingMode:    bmWallet,
			BillingModeSet: true,
		}, true
	})
	rcInactNC := models.AcquireRequestContext()
	if apiErr := rh.handlers.admitBundleNonChatEndpoint(httptest.NewRequest(http.MethodPost, "/v1/embeddings", nil), rcInactNC, "embeddings"); apiErr == nil || apiErr.Code != "bundle_seat_inactive" {
		t.Fatalf("non-chat inactive tier must return 403 bundle_seat_inactive, got %+v", apiErr)
	}
	rcInactNC.Release()
	rcInactM := models.AcquireRequestContext()
	rcInactM.Model = "glm-5.3"
	if _, _, apiErr := rh.handlers.admitBundleAnthropicRequest(context.Background(), httptest.NewRequest(http.MethodPost, "/v1/messages", nil), rcInactM, []byte(`{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"x"}]}`)); apiErr == nil || apiErr.Code != "bundle_seat_inactive" {
		t.Fatalf("/v1/messages inactive tier must return 403 bundle_seat_inactive, got %+v", apiErr)
	}
	rcInactM.Release()
	rcInactR := models.AcquireRequestContext()
	rcInactR.Model = "glm-5.3"
	if _, _, apiErr := rh.handlers.admitBundleResponsesRequest(context.Background(), httptest.NewRequest(http.MethodPost, "/v1/responses", nil), rcInactR, []byte(`{"model":"glm-5.3","input":"x"}`)); apiErr == nil || apiErr.Code != "bundle_seat_inactive" {
		t.Fatalf("/v1/responses inactive tier must return 403 bundle_seat_inactive, got %+v", apiErr)
	}
	rcInactR.Release()

	// 5. Native media hold is NOT double-counted (fit 1 image just under MaxContextTokens via single count).
	mediaBody := []byte(`{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":[{"type":"image","source":{"type":"base64","media_type":"image/png","data":"iVBORw0KGgo="}}]}]}`)
	mediaSum := tokenizer.InspectRawMultimodal(mediaBody)
	singleEst := estimateRawBodyInputTokens(mediaBody, mediaSum)
	singleHold := tokenizer.ConservativeMediaHoldTokens(mediaSum)
	if singleHold <= 0 || singleEst < singleHold || singleEst >= 2*singleHold {
		t.Fatalf("expected estimateRawBodyInputTokens to include media hold once: singleEst=%d singleHold=%d", singleEst, singleHold)
	}
	if _, bErr := rh.handlers.bundlePolicies.Policy(testTierB, false, 0); bErr != nil {
		t.Fatal(bErr)
	}
	// Configure a temporary tier with MaxContextTokens = singleEst + 10 (would fail if double-counted!).
	rh.handlers.SetBundlePolicyRegistry(buildBundlePolicyRegistry(config.OSSBundleConfig{
		Tiers: map[string]config.BundleTierConfig{
			"media_single": {
				DisplayName:         "Media Single",
				PriceUSD:            10,
				AllowStaticAPIKey:   true,
				MaxContextTokens:    singleEst + 10,
				MaxOutputTokens:     4096,
				Window5hUncapped:    true,
				WindowWeeklyBps:     5000,
				WeeklyCOGSUncapped:  true,
				Concurrency:         2,
				AllowedClasses:      []string{"oss_flagship"},
				ModelMonthlyCapsUSD: map[string]float64{"glm-5.3": 50},
			},
		},
	}))
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:    "org-media:u1",
			OrgID:      "org-media",
			UserID:     "u1",
			Tier:       catalog.BundleTier("media_single"),
			AuthMethod: "static_api_key",
		}, true
	})
	rcMedia := models.AcquireRequestContext()
	rcMedia.Model = "glm-5.3"
	if _, _, apiErr := rh.handlers.admitBundleAnthropicRequest(context.Background(), httptest.NewRequest(http.MethodPost, "/v1/messages", nil), rcMedia, mediaBody); apiErr != nil {
		t.Fatalf("native media hold appears double-counted (MaxContextTokens=%d, singleEst=%d, singleHold=%d): %+v",
			singleEst+10, singleEst, singleHold, apiErr)
	}
	rcMedia.RunFinalizers()
	rcMedia.Release()

	// 6. Slow-lane native output clamp only clamps DOWN (128 stays 128; 8192 becomes 2048).
	rh.handlers.SetBundlePolicyRegistry(buildBundlePolicyRegistry(config.OSSBundleConfig{Tiers: testBundleTierConfigs()}))
	rh.mr.HSet("bundle:{org-slow:u1}:state", "spent:pool:oss:"+catalog.BundlePeriodKey(cur, false), strconv.FormatInt(catalog.BundlePoolFullUnits, 10))
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:     "org-slow:u1",
			OrgID:       "org-slow",
			UserID:      "u1",
			Tier:        testTierB,
			AuthMethod:  "tui_jwt",
			Surface:     "omega_tui",
			Interactive: true,
			ClientIP:    "73.162.10.5",
		}, true
	})
	rcSlowSmall := models.AcquireRequestContext()
	rcSlowSmall.Model = "glm-5.3"
	smallOut, _, apiErr := rh.handlers.admitBundleAnthropicRequest(
		context.Background(),
		httptest.NewRequest(http.MethodPost, "/v1/messages", nil),
		rcSlowSmall,
		[]byte(`{"model":"glm-5.3","max_tokens":128,"messages":[{"role":"user","content":"hi"}]}`),
	)
	if apiErr != nil {
		t.Fatalf("slow-lane small max_tokens failed: %+v", apiErr)
	}
	if !strings.Contains(string(smallOut), `"max_tokens":128`) {
		t.Fatalf("slow-lane MUST NOT raise max_tokens from 128, got %s", string(smallOut))
	}
	rcSlowSmall.RunFinalizers()
	rcSlowSmall.Release()

	rcSlowBig := models.AcquireRequestContext()
	rcSlowBig.Model = "glm-5.3"
	bigOut, _, apiErr := rh.handlers.admitBundleAnthropicRequest(
		context.Background(),
		httptest.NewRequest(http.MethodPost, "/v1/messages", nil),
		rcSlowBig,
		[]byte(`{"model":"glm-5.3","max_tokens":8192,"messages":[{"role":"user","content":"hi"}]}`),
	)
	if apiErr != nil {
		t.Fatalf("slow-lane large max_tokens failed: %+v", apiErr)
	}
	if !strings.Contains(string(bigOut), `"max_tokens":2048`) {
		t.Fatalf("slow-lane MUST clamp max_tokens 8192 -> 2048, got %s", string(bigOut))
	}
	rcSlowBig.RunFinalizers()
	rcSlowBig.Release()

	// 7. KeyStore.BundleSeatMetadata ignores "inactive" static keys so Console fe1 envelopes are never poisoned.
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true})
	ks.LoadFromHashes([]auth.SyncedKey{
		{
			ID:      "k-inactive",
			KeyHash: auth.HashKey("sk-inact-test-0001"),
			Metadata: map[string]string{
				"org_id":              "org-ks",
				"user_id":             "u-ks",
				"bundle_seat_user_id": "u-ks",
				"bundle_tier":         "inactive",
				"billing_mode":        "bundle_only",
			},
		},
	})
	if md := ks.BundleSeatMetadata("org-ks", "u-ks"); md != nil {
		t.Fatalf("BundleSeatMetadata must skip inactive static keys, got %+v", md)
	}
}

func TestP0RedTeam_Round5_ClaudeNativePassThroughWithFailover_And_OptInFailClosed(t *testing.T) {
	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	cur := time.Date(2028, 6, 5, 12, 0, 0, 0, time.UTC)
	mr.SetTime(cur)

	const (
		keyBundleC  = "sk-agentcc-r5-tier-c"
		keyOptInNew = "sk-agentcc-r5-optin-unsynced"
		keyLegacy   = "sk-agentcc-r5-legacy-plain"
	)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:    "r5-tier-c",
			Key:     keyBundleC,
			KeyType: "byok",
			Metadata: map[string]string{
				"org_id":                  "org-r5",
				"user_id":                 "u-c",
				"bundle_seat_user_id":     "u-c",
				"bundle_tier":             "tier_c",
				"bundle_account_age_days": "30",
				"billing_mode":            "bundle_only",
			},
		},
		{
			Name:    "r5-optin-unsynced",
			Key:     keyOptInNew,
			KeyType: "byok",
			Metadata: map[string]string{
				"org_id":           "org-r5-optin",
				"user_id":          "u-optin",
				"use_model_bundle": "true",
			},
		},
		{
			Name:    "r5-legacy",
			Key:     keyLegacy,
			KeyType: "internal",
			Metadata: map[string]string{
				"org_id":  "org-r5-legacy",
				"user_id": "u-legacy",
				"env":     "prod",
			},
		},
	}
	// Enable global failover so messagesRoutingChain(rc, orgCfg) == true.
	cfg.Routing.Failover = config.FailoverConfig{
		Enabled:       true,
		MaxAttempts:   2,
		OnStatusCodes: []int{500, 502, 503, 504},
	}
	cfg.Routing.OSSBundle = config.OSSBundleConfig{
		Enabled:             true,
		Mode:                "serverless",
		PromoCampaignCapUSD: 10000,
		TasteCampaignCapUSD: 2000,
		TasteDailyCapUSD:    100,
		Tiers:               testBundleTierConfigs(),
		ServerlessTargets: map[string][]config.OSSTargetConfig{
			"glm-5.3": {{Provider: "parasail", Priority: 1, ZDRVerified: true}},
		},
	}

	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = reg.Close() })

	var mu sync.Mutex
	var gotBeta string
	ossProv := &mockOSSResponsesProvider{mockBundleProvider: mockBundleProvider{id: "parasail", providerType: "parasail"}}
	anthProv := &mockAnthropicHarnessProvider{
		mockBundleProvider: mockBundleProvider{id: "anthropic", providerType: "anthropic"},
		anthFn: func(ctx context.Context, reqBody []byte, headers map[string]string) ([]byte, int, error) {
			mu.Lock()
			gotBeta = headers["anthropic-beta"]
			mu.Unlock()
			return []byte(`{"id":"msg_r5","type":"message","role":"assistant","model":"claude-opus-5.5","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":100,"output_tokens":50}}`), http.StatusOK, nil
		},
	}
	reg.RegisterProvider("parasail", ossProv, []string{"glm-5.3"})
	reg.RegisterProvider("anthropic", anthProv, []string{"claude-opus-5.5"})

	ks := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", reg, pipeline.NewEngine(), ks, nil, nil, nil, nil, tenant.NewStore(), nil, rc)
	t.Cleanup(func() { _ = srv.Shutdown(context.Background()) })
	srv.SetBundleQuotaStore(redisstate.NewBundleQuotaStore(rc, cfg.Redis.Prefix, redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	}))

	post := func(path, key, body string, headers map[string]string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		for k, v := range headers {
			req.Header.Set(k, v)
		}
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}

	// 1. Direct Anthropic native provider WITH global failover enabled preserves
	// anthropic-beta and allows clear_tool_uses_* / clear_thinking_* context_management edits.
	const okBeta = "claude-code-20250219,prompt-caching-2024-07-31"
	recOK := post(
		"/v1/messages",
		keyBundleC,
		`{"model":"claude-opus-5.5","max_tokens":128,"context_management":{"edits":[{"type":"clear_tool_uses_20250919"},{"type":"clear_thinking_20251015"}]},"messages":[{"role":"user","content":"hi"}]}`,
		map[string]string{"anthropic-beta": okBeta},
	)
	if recOK.Code != http.StatusOK {
		t.Fatalf("native /v1/messages with failover enabled failed: %d %s", recOK.Code, recOK.Body.String())
	}
	if anthProv.anthHits.Load() != 1 {
		t.Fatalf("expected 1 native Anthropic hit, got %d", anthProv.anthHits.Load())
	}
	mu.Lock()
	betaSeen := gotBeta
	mu.Unlock()
	if betaSeen != okBeta {
		t.Fatalf("expected anthropic-beta %q preserved on native pass-through, got %q", okBeta, betaSeen)
	}

	// 2. compact-* beta header and compact_20260112 / malformed context_management edits are refused (400).
	for _, tc := range []struct {
		name string
		body string
		beta string
	}{
		{"beta_compact", `{"model":"claude-opus-5.5","max_tokens":128,"messages":[{"role":"user","content":"hi"}]}`, "compact-2026-01-12"},
		{"cm_compact", `{"model":"claude-opus-5.5","max_tokens":128,"context_management":{"edits":[{"type":"compact_20260112"}]},"messages":[{"role":"user","content":"hi"}]}`, ""},
		{"cm_extra_key", `{"model":"claude-opus-5.5","max_tokens":128,"context_management":{"edits":[],"extra":1},"messages":[{"role":"user","content":"hi"}]}`, ""},
		{"cm_null_edit", `{"model":"claude-opus-5.5","max_tokens":128,"context_management":{"edits":[null]},"messages":[{"role":"user","content":"hi"}]}`, ""},
		{"cm_missing_type", `{"model":"claude-opus-5.5","max_tokens":128,"context_management":{"edits":[{}]},"messages":[{"role":"user","content":"hi"}]}`, ""},
		{"cm_non_array", `{"model":"claude-opus-5.5","max_tokens":128,"context_management":{"edits":"bad"},"messages":[{"role":"user","content":"hi"}]}`, ""},
		{"cm_non_object", `{"model":"claude-opus-5.5","max_tokens":128,"context_management":[],"messages":[{"role":"user","content":"hi"}]}`, ""},
	} {
		hdrs := map[string]string{}
		if tc.beta != "" {
			hdrs["anthropic-beta"] = tc.beta
		}
		rec := post("/v1/messages", keyBundleC, tc.body, hdrs)
		if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "unsupported_field_for_managed") {
			t.Fatalf("%s: expected 400 unsupported_field_for_managed, got %d: %s", tc.name, rec.Code, rec.Body.String())
		}
	}

	// 3. Newly opted-in static key without bundle_tier fails closed (403 bundle_seat_inactive)
	// on EVERY inference and non-chat route instead of billing the wallet.
	for _, tc := range []struct {
		path string
		body string
	}{
		{"/v1/chat/completions", `{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`},
		{"/v1/messages", `{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`},
		{"/v1/responses", `{"model":"glm-5.3","max_output_tokens":64,"input":"hi"}`},
		{"/v1/embeddings", `{"model":"glm-5.3","input":"hi"}`},
	} {
		rec := post(tc.path, keyOptInNew, tc.body, nil)
		if rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "bundle_seat_inactive") {
			t.Fatalf("opted-in unsynced key %s: expected 403 bundle_seat_inactive, got %d: %s", tc.path, rec.Code, rec.Body.String())
		}
	}
	if ossProv.hits.Load() != 0 {
		t.Fatalf("opted-in unsynced key must never dispatch upstream, got %d hits", ossProv.hits.Load())
	}

	// Opt-in marker without user_id also fails closed as bundle_seat_inactive.
	if ent, ok := resolveBundleEntitlementFromMetadata(nil, map[string]string{"org_id": "org-r5-optin", "purpose": "model_bundle"}, false); !ok || string(ent.Tier) != "inactive" || ent.AuthMethod != "static_api_key" || !ent.BillingModeSet || ent.BillingMode.AllowsWalletFallback() {
		t.Fatalf("expected inactive bundle_only static_api_key entitlement for unsynced purpose=model_bundle key, got (%+v, %v)", ent, ok)
	}
	// Verified fe1 envelope without bundle_tier is unaffected by static-key opt-in fail-closed check.
	if ent, ok := resolveBundleEntitlementFromMetadata(nil, map[string]string{"org_id": "org-fe1", "user_id": "u-fe1", "surface": "omega_console"}, true); ok {
		t.Fatalf("expected hasFE1=true without bundle_tier to return ok=false, got (%+v, %v)", ent, ok)
	}

	// 4. Legacy static key without opt-in markers stays completely untouched.
	recLegacy := post("/v1/chat/completions", keyLegacy, `{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if recLegacy.Code != http.StatusOK {
		t.Fatalf("legacy key must remain untouched, got %d: %s", recLegacy.Code, recLegacy.Body.String())
	}
	if got := recLegacy.Header().Get("X-Omega-Bundle-Funding"); got != "" {
		t.Fatalf("legacy key must not carry X-Omega-Bundle-Funding, got %q", got)
	}
	if ossProv.hits.Load() != 1 {
		t.Fatalf("expected 1 upstream hit for legacy key, got %d", ossProv.hits.Load())
	}
}

func TestP0RedTeam_DynamicCampaignLimitsEndpointAuthValidationAndReset(t *testing.T) {
	mr := miniredis.RunT(t)
	cur := time.Date(2030, 6, 10, 16, 0, 0, 0, time.UTC)
	mr.SetTime(cur)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	const (
		adminTok     = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
		tierCKey     = "sk-agentcc-campaign-limits-tierc"
		tierCExtKey  = "sk-agentcc-campaign-limits-tierc-ext"
		promoStart   = "2030-06-01T00:00:00Z"
		promoExp0    = "2030-06-15T00:00:00Z"
		promoExpMid  = "2030-07-01T00:00:00Z"
		promoExp1    = "2030-07-15T00:00:00Z"
		promoPastNow = "2030-06-20T12:00:00Z"
	)
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Admin.Token = adminTok
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:    "tier-c-seat",
			Key:     tierCKey,
			KeyType: "internal",
			Metadata: map[string]string{
				"org_id":                  "org-cl",
				"user_id":                 "u-cl",
				"bundle_seat_user_id":     "u-cl",
				"bundle_tier":             "tier_c",
				"bundle_promo":            "true",
				"bundle_promo_expires_at": promoExp0,
			},
		},
		{
			Name:    "tier-c-seat-extended",
			Key:     tierCExtKey,
			KeyType: "internal",
			Metadata: map[string]string{
				"org_id":                  "org-cl",
				"user_id":                 "u-cl-ext",
				"bundle_seat_user_id":     "u-cl-ext",
				"bundle_tier":             "tier_c",
				"bundle_promo":            "true",
				"bundle_promo_expires_at": promoExp1,
			},
		},
	}
	tiers := testBundleTierConfigs()
	tcCfg := tiers["tier_c"]
	tcCfg.PromoAllowStaticAPIKey = testBoolPtr(true)
	tiers["tier_c"] = tcCfg
	cfg.Routing.OSSBundle = config.OSSBundleConfig{
		Enabled:             true,
		Mode:                "serverless",
		PromoExpiresAt:      promoExp0,
		PromoCampaignCapUSD: 10000,
		TasteCampaignCapUSD: 2000,
		TasteDailyCapUSD:    100,
		Tiers:               tiers,
		ServerlessTargets: map[string][]config.OSSTargetConfig{
			"glm-5.3": {{Provider: "parasail", Priority: 1, ZDRVerified: true}},
		},
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = reg.Close() })
	ossProv := &mockBundleProvider{id: "parasail", providerType: "parasail"}
	reg.RegisterProvider("parasail", ossProv, []string{"glm-5.3"})
	srv := New(cfg, "", reg, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, nil, nil, tenant.NewStore(), nil, rc)
	t.Cleanup(func() { _ = srv.Shutdown(context.Background()) })

	postLimits := func(tok, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/-/bundle/campaign-limits", strings.NewReader(body))
		if tok != "" {
			req.Header.Set("Authorization", "Bearer "+tok)
		}
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		srv.adminRouter.ServeHTTP(rec, req)
		return rec
	}

	getCampaignUsage := func(tok string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodGet, "/-/bundle/campaign-usage", nil)
		if tok != "" {
			req.Header.Set("Authorization", "Bearer "+tok)
		}
		rec := httptest.NewRecorder()
		srv.adminRouter.ServeHTTP(rec, req)
		return rec
	}

	// 1. Unauthenticated request refused 401/403.
	if rec := postLimits("", `{"promo_cap_usd":20000,"reason":"unauth"}`); rec.Code != http.StatusUnauthorized && rec.Code != http.StatusForbidden {
		t.Fatalf("unauthenticated POST /-/bundle/campaign-limits: status=%d want 401/403", rec.Code)
	}

	// 1b. Before promo_tranches are configured, GET /-/bundle/campaign-usage reports
	//     promo_tranches_configured=false and promo_expires_at override returns 400.
	recCU0 := getCampaignUsage(adminTok)
	if recCU0.Code != http.StatusOK {
		t.Fatalf("GET /-/bundle/campaign-usage failed: %d %s", recCU0.Code, recCU0.Body.String())
	}
	var camp0 struct {
		PromoTranchesConfigured *bool `json:"promo_tranches_configured"`
	}
	if err := json.Unmarshal(recCU0.Body.Bytes(), &camp0); err != nil {
		t.Fatal(err)
	}
	if camp0.PromoTranchesConfigured == nil || *camp0.PromoTranchesConfigured {
		t.Fatalf("expected explicit promo_tranches_configured=false before SetPromoTranches, got %s", recCU0.Body.String())
	}
	if rec := postLimits(adminTok, `{"promo_expires_at":"`+promoExp1+`","reason":"no tranches"}`); rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "promo_tranches_required") {
		t.Fatalf("expected 400 promo_tranches_required without promo_tranches, got %d: %s", rec.Code, rec.Body.String())
	}

	// Install configured promo_tranches schedule.
	tStart, _ := time.Parse(time.RFC3339, promoStart)
	tEnd, _ := time.Parse(time.RFC3339, promoExp0)
	srv.bundlePolicies.SetPromoTranches([]catalog.BundlePromoTranche{
		{ID: "tranche-final", Start: tStart, End: tEnd},
	})

	// 2. Strict validation rejects unknown fields, trailing JSON, missing reason, bad caps, and bad/past expiry.
	for _, tc := range []struct {
		name string
		body string
	}{
		{"unknown_field", `{"promo_cap_usd":20000,"extra":1,"reason":"bad"}`},
		{"trailing_json", `{"promo_cap_usd":20000,"reason":"bad"}{}`},
		{"missing_reason", `{"promo_cap_usd":20000}`},
		{"reset_with_override", `{"reset":true,"promo_cap_usd":20000,"reason":"bad"}`},
		{"zero_cap", `{"promo_cap_usd":0,"reason":"bad"}`},
		{"negative_cap", `{"taste_cap_usd":-5,"reason":"bad"}`},
		{"over_ceiling", `{"promo_cap_usd":10000001,"reason":"bad"}`},
		{"daily_gt_taste_default", `{"taste_daily_cap_usd":2500,"reason":"bad"}`},
		{"bad_expiry", `{"promo_expires_at":"not-a-date","reason":"bad"}`},
		{"past_expiry", `{"promo_expires_at":"2030-06-09T00:00:00Z","reason":"bad"}`},
		{"over_365d_expiry", `{"promo_expires_at":"2032-01-01T00:00:00Z","reason":"bad"}`},
	} {
		if rec := postLimits(adminTok, tc.body); rec.Code != http.StatusBadRequest {
			t.Fatalf("%s: status=%d want 400; body=%s", tc.name, rec.Code, rec.Body.String())
		}
	}

	// 3. Valid update applies overrides live and returns configured + effective caps.
	recOK := postLimits(adminTok, `{"promo_cap_usd":25000,"taste_cap_usd":4000,"taste_daily_cap_usd":250,"promo_expires_at":"`+promoExp1+`","reason":"expand capacity"}`)
	if recOK.Code != http.StatusOK {
		t.Fatalf("valid POST /-/bundle/campaign-limits failed: %d %s", recOK.Code, recOK.Body.String())
	}
	var camp redisstate.BundleCampaignUsageSnapshot
	if err := json.Unmarshal(recOK.Body.Bytes(), &camp); err != nil {
		t.Fatal(err)
	}
	if !camp.PromoTranchesConfigured ||
		camp.PromoCapMicros != 25_000_000_000 || camp.ConfiguredPromoCapMicros != 10_000_000_000 ||
		camp.TasteCapMicros != 4_000_000_000 || camp.TasteDayCapMicros != 250_000_000 ||
		camp.PromoExpiresAtOverride != promoExp1 || camp.OverrideReason != "expand capacity" {
		t.Fatalf("unexpected campaign snapshot: %+v", camp)
	}
	recCU1 := getCampaignUsage(adminTok)
	if recCU1.Code != http.StatusOK {
		t.Fatalf("GET /-/bundle/campaign-usage after SetPromoTranches failed: %d %s", recCU1.Code, recCU1.Body.String())
	}
	var camp1 redisstate.BundleCampaignUsageSnapshot
	if err := json.Unmarshal(recCU1.Body.Bytes(), &camp1); err != nil {
		t.Fatal(err)
	}
	if !camp1.PromoTranchesConfigured {
		t.Fatalf("expected promo_tranches_configured=true on GET /-/bundle/campaign-usage, got %+v", camp1)
	}
	// Admin usage endpoint accepts promo_expires_at and reports extended reset inside final tranche.
	admUsageReq := httptest.NewRequest(http.MethodGet, "/-/bundle/usage?subject=org-cl:u-cl-ext&tier=tier_c&promo=true&promo_expires_at="+promoExp1, nil)
	admUsageReq.Header.Set("Authorization", "Bearer "+adminTok)
	admUsageRec := httptest.NewRecorder()
	srv.adminRouter.ServeHTTP(admUsageRec, admUsageReq)
	if admUsageRec.Code != http.StatusOK {
		t.Fatalf("GET /-/bundle/usage failed: %d %s", admUsageRec.Code, admUsageRec.Body.String())
	}
	var admUsage BundleUsageResponse
	if err := json.Unmarshal(admUsageRec.Body.Bytes(), &admUsage); err != nil {
		t.Fatal(err)
	}
	if admUsage.WindowWeeklyResetsAt != promoExp1 {
		t.Fatalf("in-final-tranche admin usage window_weekly_resets_at = %q, want %q", admUsage.WindowWeeklyResetsAt, promoExp1)
	}
	if recBadPartial := postLimits(adminTok, `{"taste_daily_cap_usd":4500,"reason":"too high"}`); recBadPartial.Code != http.StatusBadRequest {
		t.Fatalf("partial taste_daily_cap_usd > retained taste_cap_usd: status=%d want 400; body=%s", recBadPartial.Code, recBadPartial.Body.String())
	}
	if recBadCombined := postLimits(adminTok, `{"promo_cap_usd":26000,"max_combined_cap_usd":29000,"reason":"over combined"}`); recBadCombined.Code != http.StatusBadRequest {
		t.Fatalf("partial promo_cap_usd + retained taste_cap_usd > max_combined_cap_usd: status=%d want 400; body=%s", recBadCombined.Code, recBadCombined.Body.String())
	}
	if recNonMono := postLimits(adminTok, `{"promo_expires_at":"`+promoExpMid+`","reason":"shorten"}`); recNonMono.Code != http.StatusBadRequest {
		t.Fatalf("non-monotonic promo_expires_at: status=%d want 400; body=%s", recNonMono.Code, recNonMono.Body.String())
	}

	// 4. GET /v1/bundle/usage reports each seat's own authoritative promo_expires_at,
	//    zdr_verified=true on OSS pools & top-level, and zdr_verified=false on frontier.
	usageReq := httptest.NewRequest(http.MethodGet, "/v1/bundle/usage", nil)
	usageReq.Header.Set("Authorization", "Bearer "+tierCKey)
	usageRec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(usageRec, usageReq)
	if usageRec.Code != http.StatusOK {
		t.Fatalf("GET /v1/bundle/usage failed: %d %s", usageRec.Code, usageRec.Body.String())
	}
	var usage BundleUsageResponse
	if err := json.Unmarshal(usageRec.Body.Bytes(), &usage); err != nil {
		t.Fatal(err)
	}
	if !usage.ZDRVerified {
		t.Fatalf("expected top-level zdr_verified=true for tier with OSS pool, got false")
	}
	if usage.PromoExpiresAt != promoExp0 {
		t.Fatalf("expected authoritative seat promo_expires_at %q (not campaign override), got %q", promoExp0, usage.PromoExpiresAt)
	}
	sawFrontier := false
	for _, p := range usage.ModelPools {
		if p.ModelID == "frontier" {
			sawFrontier = true
			if p.ZDRVerified {
				t.Fatalf("frontier pool MUST report zdr_verified=false, got true")
			}
		} else if !p.ZDRVerified {
			t.Fatalf("OSS pool %q MUST report zdr_verified=true, got false", p.ModelID)
		}
	}
	if !sawFrontier {
		t.Fatalf("expected frontier pool in tier_c usage response: %+v", usage.ModelPools)
	}

	// 4b. Advance clock past promoExp0 (before promoExp1):
	//     - skipped/non-extended seat MUST fail closed 403 promo_expired even with override!
	//     - extended seat succeeds with pinned final-tranche bucket and accurate post-settlement reset header!
	pastNow, _ := time.Parse(time.RFC3339, promoPastNow)
	mr.SetTime(pastNow)
	chatAs := func(tok string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"glm-5.3","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("Authorization", "Bearer "+tok)
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}
	if recSkip := chatAs(tierCKey); recSkip.Code != http.StatusForbidden || !strings.Contains(recSkip.Body.String(), "promo_expired") {
		t.Fatalf("non-extended seat past promoExp0 MUST fail 403 promo_expired, got %d: %s", recSkip.Code, recSkip.Body.String())
	}
	recExt := chatAs(tierCExtKey)
	if recExt.Code != http.StatusOK {
		t.Fatalf("extended seat failed: %d %s", recExt.Code, recExt.Body.String())
	}
	if gotReset := recExt.Header().Get("X-Omega-Bundle-Weekly-Reset"); gotReset != promoExp1 {
		t.Fatalf("extended seat post-settlement weekly reset header = %q, want %q", gotReset, promoExp1)
	}

	// 5. Reset clears overrides back to configured caps.
	recReset := postLimits(adminTok, `{"reset":true,"reason":"restore config"}`)
	if recReset.Code != http.StatusOK {
		t.Fatalf("reset POST /-/bundle/campaign-limits failed: %d %s", recReset.Code, recReset.Body.String())
	}
	var afterReset redisstate.BundleCampaignUsageSnapshot
	if err := json.Unmarshal(recReset.Body.Bytes(), &afterReset); err != nil {
		t.Fatal(err)
	}
	if !afterReset.PromoTranchesConfigured || afterReset.PromoCapMicros != 10_000_000_000 || afterReset.PromoExpiresAtOverride != "" {
		t.Fatalf("unexpected snapshot after reset: %+v", afterReset)
	}
}
