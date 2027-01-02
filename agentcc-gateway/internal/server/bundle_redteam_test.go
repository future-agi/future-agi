package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

const (
	testTierFreeTaste catalog.BundleTier = "tier_free"
	testTierA         catalog.BundleTier = "tier_a"
	testTierB         catalog.BundleTier = "tier_b"
	testTierC         catalog.BundleTier = "tier_c"
)

// defaultRedteamPeakTime pins miniredis server time to a deterministic peak
// UTC hour (16:00 UTC, outside the 00:00-08:00 UTC off-peak window and prior
// to 2030-06-15T00:00:00Z promo fixtures) so hold, budget, and peak-spillover
// tests never depend on wall-clock hour.
var defaultRedteamPeakTime = time.Date(2030, 6, 10, 16, 0, 0, 0, time.UTC)

func testBoolPtr(v bool) *bool { return &v }

func testBundleTierConfigs() map[string]config.BundleTierConfig {
	return map[string]config.BundleTierConfig{
		"tier_free": {
			DisplayName:           "Free Tier",
			PriceUSD:              0,
			IsTasteTier:           true,
			AllowStaticAPIKey:     false,
			AllowSlowLane:         false,
			MaxContextTokens:      128000,
			MaxOutputTokens:       catalog.BundleMaxOutputTokens,
			SlowFallbackMaxOutput: catalog.BundleSlowFallbackMaxTokens,
			DailyRequestLimit:     80,
			Window5hRequestLimit:  20,
			Concurrency:           2,
			AllowedClasses:        []string{"oss_flash"},
		},
		"tier_a": {
			DisplayName:           "Tier A",
			PriceUSD:              10,
			AllowStaticAPIKey:     true,
			AllowSlowLane:         true,
			SlowLaneWeeklyCapUSD:  5,
			MaxContextTokens:      128000,
			MaxOutputTokens:       catalog.BundleMaxOutputTokens,
			SlowFallbackMaxOutput: catalog.BundleSlowFallbackMaxTokens,
			Window5hBps:           2500,
			WindowWeeklyBps:       5000,
			WeeklyCOGSCapUSD:      15,
			Concurrency:           2,
			AllowedClasses:        []string{"oss_flash", "oss_flagship", "oss_premium"},
			ModelMonthlyCapsUSD: map[string]float64{
				"glm-5.3":             50,
				"glm-5.3-flash":       25,
				"kimi-k3.1-pro":       25,
				"deepseek-v4.1-flash": 20,
				"glm-5.4":             20,
			},
		},
		"tier_b": {
			DisplayName:           "Tier B",
			PriceUSD:              30,
			AllowStaticAPIKey:     true,
			AllowSlowLane:         true,
			SlowLaneWeeklyCapUSD:  10,
			MaxOutputTokens:       catalog.BundleMaxOutputTokens,
			SlowFallbackMaxOutput: catalog.BundleSlowFallbackMaxTokens,
			Window5hBps:           0,
			Window5hUncapped:      true,
			WindowWeeklyBps:       5000,
			WeeklyCOGSCapUSD:      120,
			Concurrency:           6,
			AllowedClasses:        []string{"oss_flash", "oss_flagship", "oss_premium"},
			ModelMonthlyCapsUSD: map[string]float64{
				"glm-5.3":             200,
				"glm-5.3-flash":       100,
				"kimi-k3.1-pro":       100,
				"deepseek-v4.1-flash": 80,
				"glm-5.4":             80,
			},
			PromoAllowStaticAPIKey: testBoolPtr(false),
			PromoAllowSlowLane:     testBoolPtr(false),
			PromoMaxContextTokens:  128000,
			PromoWindow5hBps:       2500,
			PromoWindowWeeklyBps:   5000,
			PromoWeeklyCOGSCapUSD:  15,
			PromoConcurrency:       3,
			PromoLabel:             "Promo",
			AutoChargeAfterPromo:   testBoolPtr(false),
		},
		"tier_c": {
			DisplayName:                    "Tier C",
			PriceUSD:                       90,
			AllowStaticAPIKey:              true,
			AllowSlowLane:                  true,
			SlowLaneWeeklyCapUSD:           15,
			MaxOutputTokens:                catalog.BundleMaxOutputTokens,
			SlowFallbackMaxOutput:          catalog.BundleSlowFallbackMaxTokens,
			Window5hBps:                    0,
			Window5hUncapped:               true,
			WindowWeeklyBps:                5000,
			WeeklyCOGSCapUSD:               120,
			Concurrency:                    6,
			FrontierPoolMonthlyUSD:         50,
			FrontierWindow5hBps:            2500,
			FrontierWindowWeeklyBps:        5000,
			FrontierConcurrency:            6,
			FrontierRampDays:               14,
			RampedConcurrency:              10,
			RampedFrontierWindow5hBps:      0,
			RampedFrontierWindow5hUncapped: true,
			AllowedClasses:                 []string{"oss_flash", "oss_flagship", "oss_premium", "frontier_bundle"},
			ModelMonthlyCapsUSD: map[string]float64{
				"glm-5.3":             200,
				"glm-5.3-flash":       100,
				"kimi-k3.1-pro":       100,
				"deepseek-v4.1-flash": 80,
				"glm-5.4":             80,
			},
		},
	}
}

// mockBundleProvider is an in-process Provider stub for deterministic red-team
// HTTP tests (supporting both non-streaming and mid-stream cancel streaming).
type mockBundleProvider struct {
	id           string
	providerType string
	hits         atomic.Int64
	lastReqMu    sync.Mutex
	lastReq      *models.ChatCompletionRequest
	chatFn       func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error)
	streamFn     func(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error)
}

func (m *mockBundleProvider) ID() string                { return m.id }
func (m *mockBundleProvider) ConfiguredType() string    { return m.providerType }
func (m *mockBundleProvider) BaseURLHost() string       { return m.id + ".invalid" }
func (m *mockBundleProvider) IgnoresProviderCost() bool { return true }
func (m *mockBundleProvider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	m.hits.Add(1)
	cp := *req
	m.lastReqMu.Lock()
	m.lastReq = &cp
	m.lastReqMu.Unlock()
	if m.chatFn != nil {
		return m.chatFn(ctx, req)
	}
	return &models.ChatCompletionResponse{
		ID:      "chatcmpl-test",
		Object:  "chat.completion",
		Created: time.Now().Unix(),
		Model:   req.Model,
		Choices: []models.Choice{{Index: 0, Message: models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)}, FinishReason: "stop"}},
		Usage:   &models.Usage{PromptTokens: 200, CompletionTokens: 100, TotalTokens: 300},
	}, nil
}
func (m *mockBundleProvider) StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	m.hits.Add(1)
	if m.streamFn != nil {
		return m.streamFn(ctx, req)
	}
	ch := make(chan models.StreamChunk, 1)
	errCh := make(chan error, 1)
	close(ch)
	close(errCh)
	return ch, errCh
}
func (m *mockBundleProvider) ListModels(context.Context) ([]models.ModelObject, error) {
	return nil, nil
}
func (m *mockBundleProvider) Close() error { return nil }

type redteamHarness struct {
	t           *testing.T
	mr          *miniredis.Miniredis
	redisClient *redisstate.Client
	quotaStore  *redisstate.BundleQuotaStore
	ossCtrl     *routing.OSSRoutingController
	dcGate      *catalog.DatacenterIPGate
	registry    *providers.Registry
	handlers    *Handlers
	ossProv     *mockBundleProvider
	sglangProv  *mockBundleProvider
	claudeProv  *mockBundleProvider
}

func newRedteamHarness(t *testing.T, withFailoverToProprietary bool) *redteamHarness {
	t.Helper()
	mr := miniredis.RunT(t)
	mr.SetTime(defaultRedteamPeakTime)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	quotaStore := redisstate.NewBundleQuotaStore(rc, "", redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
	})
	dcGate, err := catalog.NewDatacenterIPGate(nil, nil)
	if err != nil {
		t.Fatal(err)
	}

	ossProv := &mockBundleProvider{id: "parasail", providerType: "parasail"}
	sglangProv := &mockBundleProvider{id: "sglang_flash_2xb200", providerType: "sglang_dedicated"}
	claudeProv := &mockBundleProvider{id: "anthropic", providerType: "anthropic"}

	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = reg.Close() })
	// Register sglang_flash_2xb200 AFTER parasail deliberately to prove serverless
	// mode NEVER hits dedicated SGLang even when SGLang would win registry default!
	reg.RegisterProvider("parasail", ossProv, []string{"glm-5.3", "glm-5.3-flash", "kimi-k3.1-pro", "deepseek-v4.1-flash", "glm-5.4"})
	reg.RegisterProvider("sglang_flash_2xb200", sglangProv, []string{"glm-5.3-flash", "deepseek-v4.1-flash"})
	claudeModels := []string{"claude-opus-5.5", "claude-fable-5"}
	if withFailoverToProprietary {
		claudeModels = append(claudeModels, "glm-5.3")
	}
	reg.RegisterProvider("anthropic", claudeProv, claudeModels)

	var fo *routing.Failover
	hm := routing.NewHealthMonitor(routing.NewLatencyTracker(0.3), nil)
	if withFailoverToProprietary {
		rCfg := config.RoutingConfig{
			DefaultStrategy: "weighted",
			Failover: config.FailoverConfig{
				Enabled:       true,
				MaxAttempts:   3,
				OnStatusCodes: []int{500, 502, 503, 504},
			},
			Targets: map[string][]config.RoutingTargetConfig{
				"glm-5.3": {
					{Provider: "parasail", Priority: 1, Weight: 100},
					{Provider: "anthropic", Priority: 2, Weight: 100}, // adversarial failover target!
				},
			},
		}
		if err := reg.ReloadRouter(rCfg, hm); err != nil {
			t.Fatal(err)
		}
		fo = routing.NewFailover(rCfg.Failover, reg.Router(), nil, nil)
	}

	ossCtrl, err := routing.NewOSSRoutingController(routing.OSSRoutingConfig{
		DedicatedTargets: map[string][]routing.OSSTarget{
			"glm-5.3-flash": {
				{ProviderID: "sglang_flash_2xb200", ProviderType: "sglang_dedicated", Priority: 1, MaxConcurrent: 2, SaturationRatio: 0.5, ZDRVerified: true, EvalBatchFill: true},
			},
			"deepseek-v4.1-flash": {
				{ProviderID: "sglang_flash_2xb200", ProviderType: "sglang_dedicated", Priority: 1, MaxConcurrent: 2, SaturationRatio: 0.5, ZDRVerified: true, EvalBatchFill: true},
			},
		},
		ServerlessTargets: map[string][]routing.OSSTarget{
			"glm-5.3-flash":       {{ProviderID: "parasail", ProviderType: "parasail", Priority: 2, ZDRVerified: true}},
			"deepseek-v4.1-flash": {{ProviderID: "parasail", ProviderType: "parasail", Priority: 2, ZDRVerified: true}},
			"glm-5.3":             {{ProviderID: "parasail", ProviderType: "parasail", Priority: 2, ZDRVerified: true}},
			"kimi-k3.1-pro":       {{ProviderID: "parasail", ProviderType: "parasail", Priority: 2, ZDRVerified: true}},
			"glm-5.4":             {{ProviderID: "parasail", ProviderType: "parasail", Priority: 2, ZDRVerified: true}},
		},
	})
	if err != nil {
		t.Fatal(err)
	}

	engine := pipeline.NewEngine()
	h := NewHandlers(reg, engine, 10<<20, 30*time.Second, 60*time.Second, fo, nil, nil, hm, nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, nil, nil, nil)
	h.SetBundleEnabled(true)
	h.SetBundlePolicyRegistry(buildBundlePolicyRegistry(config.OSSBundleConfig{Tiers: testBundleTierConfigs()}))
	h.SetBundleQuotaStore(quotaStore)
	h.SetOSSRoutingController(ossCtrl)
	h.SetDatacenterIPGate(dcGate)

	return &redteamHarness{
		t:           t,
		mr:          mr,
		redisClient: rc,
		quotaStore:  quotaStore,
		ossCtrl:     ossCtrl,
		dcGate:      dcGate,
		registry:    reg,
		handlers:    h,
		ossProv:     ossProv,
		sglangProv:  sglangProv,
		claudeProv:  claudeProv,
	}
}

func (rh *redteamHarness) postChat(body string, headers map[string]string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.RemoteAddr = "73.162.10.5:54321"
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	rec := httptest.NewRecorder()
	rh.handlers.ChatCompletion(rec, req)
	return rec
}

func TestRedTeam_50WayHTTPBurstAtTwoCentsRemaining(t *testing.T) {
	rh := newRedteamHarness(t, false)
	// Pre-burn 99.94% of tier A shared monthly pool (49.97 USD of 50 USD GLM-5.3 allowance = 999,400,000 units),
	// leaving only 600,000 units (0.03 USD of GLM-5.3).
	// With max_tokens=6000 on glm-5.3 (4.40 USD/M output), hold is ~0.0265 USD (~530,000 units).
	// Out of 50 simultaneous HTTP goroutines, STRICTLY 1 may succeed and 49 MUST be denied!
	periodKey := catalog.BundlePeriodKey(defaultRedteamPeakTime, false)
	rh.mr.HSet("bundle:{org-b:burst-http}:state", "spent:pool:oss:"+periodKey, "999400000")
	rh.ossProv.chatFn = func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		time.Sleep(20 * time.Millisecond)
		return &models.ChatCompletionResponse{
			ID:      "chatcmpl-burst",
			Object:  "chat.completion",
			Created: time.Now().Unix(),
			Model:   req.Model,
			Choices: []models.Choice{{Index: 0, Message: models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)}, FinishReason: "stop"}},
			Usage:   &models.Usage{PromptTokens: 100, CompletionTokens: 6000, TotalTokens: 6100},
		}, nil
	}

	bm, bmSet := keyscope.ParseBillingMode(map[string]string{keyscope.MetaBillingMode: keyscope.BillingModeBundleOnly})
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:        "org-b:burst-http",
			OrgID:          "org-b",
			UserID:         "burst-http",
			Tier:           testTierA,
			AuthMethod:     "static_api_key",
			BillingMode:    bm,
			BillingModeSet: bmSet,
		}, true
	})

	const workers = 50
	var okCount, rejectCount atomic.Int32
	var wg sync.WaitGroup
	start := make(chan struct{})
	body := `{"model":"glm-5.3","max_tokens":6000,"messages":[{"role":"user","content":"hello"}]}`

	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			rec := rh.postChat(body, nil)
			if rec.Code == http.StatusOK {
				okCount.Add(1)
			} else if rec.Code == http.StatusTooManyRequests {
				rejectCount.Add(1)
			} else {
				t.Errorf("unexpected HTTP status %d: %s", rec.Code, rec.Body.String())
			}
		}()
	}
	close(start)
	wg.Wait()

	if okCount.Load() != 1 || rejectCount.Load() != 49 {
		t.Fatalf("50-way HTTP burst: ok=%d rejected=%d, want ok=1 rejected=49", okCount.Load(), rejectCount.Load())
	}
}

func TestRedTeam_RedisDownFailClosedHTTP503(t *testing.T) {
	rh := newRedteamHarness(t, false)
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{Subject: "u-down", Tier: testTierA, AuthMethod: "static_api_key"}, true
	})

	// Kill Redis -> gateway MUST fail closed with HTTP 503 and NEVER call upstream!
	rh.mr.Close()
	rec := rh.postChat(`{"model":"glm-5.3-flash","max_tokens":256,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status=%d, want 503 fail-closed; body=%s", rec.Code, rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), "bundle_quota_unavailable") {
		t.Fatalf("expected bundle_quota_unavailable error code, got %s", rec.Body.String())
	}
	if rh.ossProv.hits.Load() != 0 {
		t.Fatal("upstream provider was called while Redis was down!")
	}
}

func TestRedTeam_ModelConfusionAutoBypassAndPayloadClamps(t *testing.T) {
	rh := newRedteamHarness(t, false)
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{Subject: "u-oss20", Tier: testTierB, AuthMethod: "static_api_key"}, true
	})

	// 1. Model-confusion & Frontier/excluded attacks on OSS-only tier -> HTTP 403!
	for _, model := range []string{
		"claude-opus-5.5",
		"anthropic/claude-fable-5",
		"parasail/claude-opus-5.5",
		"z-ai/gpt-6.3-astra",
		"openai/gpt-6.3-astra:free",
		"openai/o3-deep-research",
		"openai/sora-2",
		"openai/dall-e-3",
	} {
		rec := rh.postChat(`{"model":"`+model+`","messages":[{"role":"user","content":"hi"}]}`, nil)
		if rec.Code != http.StatusForbidden {
			t.Errorf("model %q on tier_b: status=%d want 403; body=%s", model, rec.Code, rec.Body.String())
		}
	}

	// 2. auto / omega-default / openrouter/auto MUST resolve strictly inside OSS pool!
	for _, alias := range []string{"auto", "omega-default", "openrouter/auto"} {
		rec := rh.postChat(`{"model":"`+alias+`","n":6,"max_tokens":65536,"messages":[{"role":"user","content":"write a detailed compiler"}]}`, map[string]string{
			"x-agentcc-auto-preference": "quality",
		})
		if rec.Code != http.StatusOK {
			t.Fatalf("alias %q failed: status=%d body=%s", alias, rec.Code, rec.Body.String())
		}
		rh.ossProv.lastReqMu.Lock()
		sent := rh.ossProv.lastReq
		rh.ossProv.lastReqMu.Unlock()
		if sent == nil || routing.IsProprietaryModel(sent.Model) {
			t.Fatalf("alias %q routed to proprietary model %v!", alias, sent)
		}
		if sent.N == nil || *sent.N != 1 {
			t.Fatalf("alias %q did not clamp n=1: %v", alias, sent.N)
		}
		if sent.MaxTokens == nil || *sent.MaxTokens > 16384 {
			t.Fatalf("alias %q did not clamp max_tokens<=16384: %v", alias, sent.MaxTokens)
		}
	}
	if rh.claudeProv.hits.Load() != 0 {
		t.Fatal("proprietary Claude provider was hit by tier_b auto!")
	}

	// 3. Excluded endpoints (audio, image, video) MUST return HTTP 403 for bundle callers.
	imgReq := httptest.NewRequest(http.MethodPost, "/v1/images/generations", strings.NewReader(`{"model":"dall-e-3","prompt":"cat"}`))
	imgRec := httptest.NewRecorder()
	rh.handlers.CreateImage(imgRec, imgReq)
	if imgRec.Code != http.StatusForbidden || !strings.Contains(imgRec.Body.String(), "bundle_endpoint_excluded") {
		t.Fatalf("CreateImage on bundle: status=%d body=%s", imgRec.Code, imgRec.Body.String())
	}
	speechReq := httptest.NewRequest(http.MethodPost, "/v1/audio/speech", strings.NewReader(`{"model":"tts-1","input":"hi","voice":"alloy"}`))
	speechRec := httptest.NewRecorder()
	rh.handlers.CreateSpeech(speechRec, speechReq)
	if speechRec.Code != http.StatusForbidden || !strings.Contains(speechRec.Body.String(), "bundle_endpoint_excluded") {
		t.Fatalf("CreateSpeech on bundle: status=%d body=%s", speechRec.Code, speechRec.Body.String())
	}
}

func TestRedTeam_OSSFailoverIsolationNeverHitsClaude(t *testing.T) {
	rh := newRedteamHarness(t, true) // Failover configured: parasail (priority 1) -> anthropic (priority 2)!
	rh.ossProv.chatFn = func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		return nil, models.ErrUpstreamProvider(http.StatusServiceUnavailable, "parasail overloaded")
	}
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{Subject: "u-iso", Tier: testTierB, AuthMethod: "static_api_key"}, true
	})

	rec := rh.postChat(`{"model":"glm-5.3","max_tokens":512,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 fail-closed when OSS target fails, got %d: %s", rec.Code, rec.Body.String())
	}
	if rh.claudeProv.hits.Load() != 0 {
		t.Fatalf("CRITICAL VIOLATION: OSS bundle failed over to proprietary Anthropic (%d hits)!", rh.claudeProv.hits.Load())
	}
}

func TestRedTeam_StaticKeyBlockedOnPromoAndDatacenterGate(t *testing.T) {
	rh := newRedteamHarness(t, false)

	// 1. Raw static API key blocked on promotional tier.
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:    "u-promo-static",
			Tier:       testTierB,
			IsPromo:    true,
			AuthMethod: "static_api_key",
			ClientIP:   "73.162.10.5",
		}, true
	})
	rec := rh.postChat(`{"model":"glm-5.3-flash","max_tokens":128,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "static_key_not_allowed_on_promo") {
		t.Fatalf("expected 403 static_key_not_allowed_on_promo, got %d: %s", rec.Code, rec.Body.String())
	}

	// 2. Datacenter IP blocked on free interactive TUI token, bypassed ONLY with verified fe1 envelope.
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		hasFE1 := r.Header.Get("X-Test-Verified-FE1") == "1"
		return BundleEntitlement{
			Subject:                "u-promo-dc",
			Tier:                   testTierFreeTaste,
			AuthMethod:             "tui_jwt",
			Surface:                "omega_tui",
			ClientIP:               "3.15.20.1", // AWS EC2
			HasVerifiedFE1Envelope: hasFE1,
			Interactive:            true,
		}, true
	})
	rec = rh.postChat(`{"model":"glm-5.3-flash","max_tokens":128,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "datacenter_ip_blocked") {
		t.Fatalf("expected 403 datacenter_ip_blocked for AWS IP, got %d: %s", rec.Code, rec.Body.String())
	}
	rec = rh.postChat(`{"model":"glm-5.3-flash","max_tokens":128,"messages":[{"role":"user","content":"hi"}]}`, map[string]string{
		"X-Test-Verified-FE1": "1",
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("verified fe1 envelope should bypass datacenter gate, got %d: %s", rec.Code, rec.Body.String())
	}
}

func TestRedTeam_BundleOnlyHardStopDoesNotTouchWallet(t *testing.T) {
	rh := newRedteamHarness(t, false)
	if err := rh.quotaStore.SeedWalletBalance(context.Background(), "org-h:u-hardstop", 100_000_000); err != nil {
		t.Fatal(err)
	}
	// Exhaust 100% of shared OSS pool on tier_a.
	periodKey := catalog.BundlePeriodKey(defaultRedteamPeakTime, false)
	rh.mr.HSet("bundle:{org-h:u-hardstop}:state", "spent:pool:oss:"+periodKey, "1000000000")

	bm, bmSet := keyscope.ParseBillingMode(map[string]string{keyscope.MetaBillingMode: keyscope.BillingModeBundleOnly})
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:        "org-h:u-hardstop",
			OrgID:          "org-h",
			UserID:         "u-hardstop",
			Tier:           testTierA,
			AuthMethod:     "static_api_key",
			BillingMode:    bm,
			BillingModeSet: bmSet,
		}, true
	})

	rec := rh.postChat(`{"model":"glm-5.3","max_tokens":256,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if rec.Code != http.StatusTooManyRequests {
		t.Fatalf("expected 429 hard stop for bundle_only, got %d: %s", rec.Code, rec.Body.String())
	}
	bal, err := rh.quotaStore.GetWalletBalance(context.Background(), "org-h:u-hardstop")
	if err != nil || bal != 100_000_000 {
		t.Fatalf("bundle_only hard stop touched paid wallet! balance=%d want 100000000", bal)
	}

	// Verify billing_mode is platform-reserved: allowed via key sync, blocked on Create & Update!
	if !auth.IsReservedMetadataKey(keyscope.MetaBillingMode) {
		t.Fatal("billing_mode must be reserved in auth.KeyStore")
	}
	if len(auth.NotPlatformSetMetadata(map[string]string{keyscope.MetaBillingMode: keyscope.BillingModeBundleOnly})) != 0 {
		t.Fatal("billing_mode must be platform-settable via key sync")
	}
	if len(auth.NotCreateSettableMetadata(map[string]string{keyscope.MetaBillingMode: keyscope.BillingModeBundleOnly})) == 0 {
		t.Fatal("billing_mode must be blocked on key creation")
	}
}

func TestRedTeam_MidStreamDisconnectWithoutUsageSettlesHoldAndReleasesLeases(t *testing.T) {
	rh := newRedteamHarness(t, false)
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:    "u-stream",
			Tier:       testTierA,
			AuthMethod: "static_api_key",
		}, true
	})

	// Stream sends 2 partial chunks then blocks until client cancels mid-stream.
	chunkSent := make(chan struct{})
	rh.ossProv.streamFn = func(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
		ch := make(chan models.StreamChunk, 4)
		errCh := make(chan error, 1)
		go func() {
			defer close(ch)
			defer close(errCh)
			c1 := "partial answer chunk one "
			c2 := "chunk two"
			ch <- models.StreamChunk{
				ID:    "str-1",
				Model: req.Model,
				Choices: []models.StreamChoice{{
					Index: 0,
					Delta: models.Delta{Role: "assistant", Content: &c1},
				}},
			}
			ch <- models.StreamChunk{
				ID:    "str-1",
				Model: req.Model,
				Choices: []models.StreamChoice{{
					Index: 0,
					Delta: models.Delta{Content: &c2},
				}},
			}
			close(chunkSent)
			<-ctx.Done()
		}()
		return ch, errCh
	}

	reqCtx, cancel := context.WithCancel(context.Background())
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(
		`{"model":"glm-5.3","stream":true,"max_tokens":16384,"messages":[{"role":"user","content":"write a very long essay"}]}`,
	)).WithContext(reqCtx)
	req.Header.Set("Content-Type", "application/json")
	req.RemoteAddr = "73.162.10.5:54321"
	rec := httptest.NewRecorder()

	done := make(chan struct{})
	go func() {
		defer close(done)
		rh.handlers.ChatCompletion(rec, req)
	}()

	select {
	case <-chunkSent:
	case <-done:
		t.Fatalf("ChatCompletion returned before stream started: status=%d body=%s", rec.Code, rec.Body.String())
	}
	time.Sleep(30 * time.Millisecond)
	cancel() // Simulate abrupt mid-stream client disconnect!
	<-done

	now := defaultRedteamPeakTime
	periodKey := catalog.BundlePeriodKey(now, false)
	wk := catalog.BundleWeekTrancheKey(now, false)
	day := now.Format("2006-01-02")
	snap, err := rh.quotaStore.Snapshot(context.Background(), "u-stream", periodKey, "glm-5.3", wk, day)
	if err != nil {
		t.Fatal(err)
	}
	// Pre-flight hold for max_tokens=16384 on glm-5.3 ($4.40/M output) is ~$0.0722 (72,202 micros).
	// Under hardened P0-3 fail-closed settlement, a mid-stream caller abort without
	// authoritative upstream usage settles at the worst-case pre-flight hold (so hidden
	// reasoning tokens cannot leak free), clears held counters, and releases concurrency!
	if snap.OSSPoolHeldUnits != 0 || snap.ModelHeldMicros != 0 {
		t.Fatalf("leaked pre-flight hold after mid-stream disconnect: poolHeld=%d modelHeld=%d", snap.OSSPoolHeldUnits, snap.ModelHeldMicros)
	}
	if snap.PrimaryConcurrency != 0 {
		t.Fatalf("leaked concurrency lease after mid-stream disconnect: conc=%d", snap.PrimaryConcurrency)
	}
	if snap.ModelSpentMicros < 50_000 {
		t.Fatalf("expected fail-closed hold settlement (spent >= 50000 micros), got spent=%d", snap.ModelSpentMicros)
	}
}

func TestRedTeam_AdminZeroDowntimeFlipAndKillSwitchEndpoints(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Admin.Token = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
	cfg.Routing.OSSBundle = config.OSSBundleConfig{
		Enabled:                true,
		Mode:                   "serverless",
		FlashFlipMonthlyUSD:    3000,
		FlagshipFlipMonthlyUSD: 9000,
		PromoCampaignCapUSD:    10000,
		TasteCampaignCapUSD:    2000,
		TasteDailyCapUSD:       100,
		Tiers:                  testBundleTierConfigs(),
		DedicatedTargets: map[string][]config.OSSTargetConfig{
			"glm-5.3-flash": {{Provider: "sglang_flash_2xb200", Priority: 1, MaxConcurrent: 64, SaturationRatio: 0.85, ZDRVerified: true, EvalBatchFill: true}},
		},
		ServerlessTargets: map[string][]config.OSSTargetConfig{
			"glm-5.3-flash": {{Provider: "parasail", Priority: 2, ZDRVerified: true}},
		},
	}

	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = reg.Close() })
	srv := New(cfg, "", reg, pipeline.NewEngine(), nil, nil, nil, nil, nil, nil, nil, rc)
	srv.SetBundleQuotaStore(redisstate.NewBundleQuotaStore(rc, ""))

	authHeader := "Bearer " + cfg.Admin.Token

	// 1. GET /-/oss-routing/status -> default serverless, readiness false.
	req := httptest.NewRequest(http.MethodGet, "/-/oss-routing/status", nil)
	req.Header.Set("Authorization", authHeader)
	rec := httptest.NewRecorder()
	srv.adminRouter.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /-/oss-routing/status: %d %s", rec.Code, rec.Body.String())
	}
	var snap routing.OSSRoutingSnapshot
	if err := json.Unmarshal(rec.Body.Bytes(), &snap); err != nil {
		t.Fatal(err)
	}
	if snap.Mode != routing.OSSRoutingModeServerless || snap.Readiness.FlashReady {
		t.Fatalf("unexpected initial status: %+v", snap)
	}

	// 2. Record $100/day Flash demand ($3,000/mo run-rate) -> flash_ready flips true!
	srv.OSSRoutingController().DemandTracker().Record(routing.OSSDemandEvent{
		Model:             "glm-5.3-flash",
		ModelClass:        "oss_flash",
		SpendMicros:       100_000_000,
		InputTokens:       2_000_000,
		CachedInputTokens: 1_800_000,
	})

	// 3. POST /-/oss-routing/mode -> live zero-downtime flip to hybrid!
	flipReq := httptest.NewRequest(http.MethodPost, "/-/oss-routing/mode", bytes.NewBufferString(`{"mode":"hybrid","reason":"dedicated_flip_flash_ready"}`))
	flipReq.Header.Set("Authorization", authHeader)
	flipRec := httptest.NewRecorder()
	srv.adminRouter.ServeHTTP(flipRec, flipReq)
	if flipRec.Code != http.StatusOK {
		t.Fatalf("POST /-/oss-routing/mode: %d %s", flipRec.Code, flipRec.Body.String())
	}
	if err := json.Unmarshal(flipRec.Body.Bytes(), &snap); err != nil {
		t.Fatal(err)
	}
	if snap.Mode != routing.OSSRoutingModeHybrid || !snap.Readiness.FlashReady || snap.Readiness.RecommendedMode != routing.OSSRoutingModeHybrid {
		t.Fatalf("unexpected post-flip status: %+v", snap)
	}

	// 4. POST /-/bundle/freeze -> toggles global Redis bundle:freeze:promo kill-switch!
	freezeReq := httptest.NewRequest(http.MethodPost, "/-/bundle/freeze", bytes.NewBufferString(`{"frozen":true,"reason":"incident"}`))
	freezeReq.Header.Set("Authorization", authHeader)
	freezeRec := httptest.NewRecorder()
	srv.adminRouter.ServeHTTP(freezeRec, freezeReq)
	if freezeRec.Code != http.StatusOK {
		t.Fatalf("POST /-/bundle/freeze: %d %s", freezeRec.Code, freezeRec.Body.String())
	}
	frozen, err := srv.bundleQuota.IsPromoFrozen(context.Background())
	if err != nil || !frozen {
		t.Fatalf("expected IsPromoFrozen=true, got (%v, %v)", frozen, err)
	}
}

func TestRedTeam_EndToEndDualModeOSSDispatchFlipSpilloverAndFailover(t *testing.T) {
	rh := newRedteamHarness(t, true)
	// Pin controller clock to peak UTC hour (16:00 UTC) so peak saturation cap (1 of 2) is active.
	peakNow := defaultRedteamPeakTime
	ossCtrl, err := routing.NewOSSRoutingController(routing.OSSRoutingConfig{
		OffPeakStartHourUTC: 0,
		OffPeakEndHourUTC:   8,
		DedicatedTargets: map[string][]routing.OSSTarget{
			"glm-5.3-flash": {
				{ProviderID: "sglang_flash_2xb200", ProviderType: "sglang_dedicated", Priority: 1, MaxConcurrent: 2, SaturationRatio: 0.5, ZDRVerified: true, EvalBatchFill: true},
			},
		},
		ServerlessTargets: map[string][]routing.OSSTarget{
			"glm-5.3-flash": {{ProviderID: "parasail", ProviderType: "parasail", Priority: 2, ZDRVerified: true}},
		},
		Now: func() time.Time { return peakNow },
	})
	if err != nil {
		t.Fatal(err)
	}
	rh.ossCtrl = ossCtrl
	rh.handlers.SetOSSRoutingController(ossCtrl)

	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:                "u-dual",
			Tier:                   testTierB,
			AuthMethod:             "static_api_key",
			EvalFlex:               r.Header.Get("X-Test-Eval-Flex") == "1",
			HasVerifiedFE1Envelope: r.Header.Get("X-Test-Eval-Flex") == "1",
		}, true
	})

	body := `{"model":"glm-5.3-flash","max_tokens":256,"messages":[{"role":"user","content":"hello"}]}`

	// 1. Default serverless mode: 0 hits to dedicated SGLang, 100% hits to serverless Parasail!
	for i := 0; i < 3; i++ {
		rec := rh.postChat(body, nil)
		if rec.Code != http.StatusOK {
			t.Fatalf("serverless req %d: status=%d body=%s", i, rec.Code, rec.Body.String())
		}
	}
	if rh.sglangProv.hits.Load() != 0 || rh.ossProv.hits.Load() != 3 {
		t.Fatalf("serverless mode leaked traffic to dedicated: sglang=%d parasail=%d (want 0, 3)",
			rh.sglangProv.hits.Load(), rh.ossProv.hits.Load())
	}

	// 2. Live zero-downtime flip -> hybrid: primary traffic now hits dedicated SGLang!
	if _, err := rh.ossCtrl.SetMode(routing.OSSRoutingModeHybrid, "dedicated_flip"); err != nil {
		t.Fatal(err)
	}
	rec := rh.postChat(body, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("hybrid primary: status=%d body=%s", rec.Code, rec.Body.String())
	}
	if rh.sglangProv.hits.Load() != 1 || rh.ossProv.hits.Load() != 3 {
		t.Fatalf("hybrid mode did not route to dedicated SGLang: sglang=%d parasail=%d (want 1, 3)",
			rh.sglangProv.hits.Load(), rh.ossProv.hits.Load())
	}

	// 3. Peak saturation spillover: hold SGLang's 1 peak slot open; 2nd normal peak request
	// spills over automatically to Parasail, while an eval-flex request utilizes slot #2 on SGLang!
	slot1Entered := make(chan struct{})
	slot1Release := make(chan struct{})
	var slot1Once sync.Once
	rh.sglangProv.chatFn = func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		slot1Once.Do(func() { close(slot1Entered) })
		<-slot1Release
		return &models.ChatCompletionResponse{
			ID: "sglang-ok", Object: "chat.completion", Model: req.Model,
			Choices: []models.Choice{{Index: 0, Message: models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)}, FinishReason: "stop"}},
			Usage:   &models.Usage{PromptTokens: 50, CompletionTokens: 20, TotalTokens: 70},
		}, nil
	}

	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		r1 := rh.postChat(body, nil)
		if r1.Code != http.StatusOK {
			t.Errorf("hybrid req 1: %d %s", r1.Code, r1.Body.String())
		}
	}()
	<-slot1Entered

	// 2nd normal peak request MUST spill over to Parasail without blocking!
	spillRec := rh.postChat(body, nil)
	if spillRec.Code != http.StatusOK {
		t.Fatalf("peak spillover failed: %d %s", spillRec.Code, spillRec.Body.String())
	}
	if rh.ossProv.hits.Load() != 4 {
		t.Fatalf("expected peak spillover hit on Parasail (4), got %d", rh.ossProv.hits.Load())
	}

	// Eval-flex request fills dedicated slot #2 up to full MaxConcurrent=2!
	slot2Done := make(chan int, 1)
	go func() {
		rEval := rh.postChat(body, map[string]string{"X-Test-Eval-Flex": "1"})
		slot2Done <- rEval.Code
	}()
	time.Sleep(25 * time.Millisecond)
	close(slot1Release)
	wg.Wait()
	if code := <-slot2Done; code != http.StatusOK {
		t.Fatalf("eval-flex batch fill failed: %d", code)
	}
	if rh.sglangProv.hits.Load() != 3 {
		t.Fatalf("expected eval-flex to fill dedicated slot #2 (total sglang hits=3), got %d", rh.sglangProv.hits.Load())
	}

	// 4. Runtime fault failover: SGLang returns 503 -> automatic in-request failover to Parasail (HTTP 200)!
	rh.sglangProv.chatFn = func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		return nil, models.ErrUpstreamProvider(http.StatusServiceUnavailable, "sglang node down")
	}
	foRec := rh.postChat(body, nil)
	if foRec.Code != http.StatusOK {
		t.Fatalf("hybrid runtime fault failover to Parasail failed: %d %s", foRec.Code, foRec.Body.String())
	}
	if rh.ossProv.hits.Load() != 5 {
		t.Fatalf("expected failover hit on Parasail (5), got %d", rh.ossProv.hits.Load())
	}

	// 5. Unhealthy dedicated SGLang -> routes directly to Parasail without hitting SGLang!
	sglangBefore := rh.sglangProv.hits.Load()
	rh.ossCtrl.SetTargetHealth("sglang_flash_2xb200", false)
	unhealthyRec := rh.postChat(body, nil)
	if unhealthyRec.Code != http.StatusOK || rh.sglangProv.hits.Load() != sglangBefore || rh.ossProv.hits.Load() != 6 {
		t.Fatalf("unhealthy dedicated routing failed: code=%d sglang=%d->%d parasail=%d",
			unhealthyRec.Code, sglangBefore, rh.sglangProv.hits.Load(), rh.ossProv.hits.Load())
	}
	if rh.claudeProv.hits.Load() != 0 {
		t.Fatalf("proprietary Claude was hit (%d times)!", rh.claudeProv.hits.Load())
	}
}

func TestRedTeam_NonChatLLMEndpointsBlockedForBundle(t *testing.T) {
	rh := newRedteamHarness(t, false)
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:    "u-nonchat",
			Tier:       testTierA,
			AuthMethod: "static_api_key",
		}, true
	})

	// 1. Direct handler checks across ALL excluded non-chat LLM endpoints.
	// Note: /v1/messages (Claude Code) and /v1/responses (Codex CLI) are admitted
	// through the shared bundle admission engine (and tested in bundle_p0_redteam_test.go).
	cases := []struct {
		name    string
		method  string
		path    string
		body    string
		handler http.HandlerFunc
	}{
		{"anthropic_count_tokens", http.MethodPost, "/v1/messages/count_tokens", `{"model":"claude-opus-5.5","messages":[{"role":"user","content":"hi"}]}`, rh.handlers.AnthropicCountTokens},
		{"completions", http.MethodPost, "/v1/completions", `{"model":"glm-5.3","prompt":"hi"}`, rh.handlers.TextCompletion},
		{"embeddings", http.MethodPost, "/v1/embeddings", `{"model":"text-embedding-3-large","input":"hi"}`, rh.handlers.CreateEmbedding},
		{"rerank", http.MethodPost, "/v1/rerank", `{"model":"rerank-1","query":"q","documents":["d1"]}`, rh.handlers.Rerank},
		{"genai_generate", http.MethodPost, "/v1beta/models/gemini-3-pro:generateContent?model_action=gemini-3-pro:generateContent", `{"contents":[{"parts":[{"text":"hi"}]}]}`, rh.handlers.GenAIHandler},
	}
	for _, tc := range cases {
		t.Run("direct/"+tc.name, func(t *testing.T) {
			req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(tc.body))
			req.Header.Set("Content-Type", "application/json")
			rec := httptest.NewRecorder()
			tc.handler(rec, req)
			if rec.Code != http.StatusForbidden {
				t.Errorf("%s: status=%d want 403; body=%s", tc.name, rec.Code, rec.Body.String())
			}
		})
	}

	// 2. Middleware guard blocks ANY excluded /v1/* or /v1beta/* route while admitting
	//    canonical chat, /v1/messages (Claude Code), and /v1/responses (Codex CLI).
	guarded := bundleEndpointGuard(rh.handlers, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	for _, path := range []string{"/v1/messages/count_tokens", "/v1/completions", "/v1/embeddings", "/v1/rerank", "/v1/future_endpoint", "/v1beta/models/gemini-3-pro:generateContent"} {
		req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(`{}`))
		rec := httptest.NewRecorder()
		guarded.ServeHTTP(rec, req)
		if rec.Code != http.StatusForbidden {
			t.Errorf("bundleEndpointGuard(%s): status=%d want 403; body=%s", path, rec.Code, rec.Body.String())
		}
	}
	for _, tc := range [][2]string{
		{http.MethodGet, "/v1/models"},
		{http.MethodPost, "/v1/chat/completions"},
		{http.MethodPost, "/v1/messages"},
		{http.MethodPost, "/v1/responses"},
	} {
		req := httptest.NewRequest(tc[0], tc[1], strings.NewReader(`{}`))
		rec := httptest.NewRecorder()
		guarded.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Errorf("bundleEndpointGuard(%s %s): status=%d want 200", tc[0], tc[1], rec.Code)
		}
	}
	if rh.ossProv.hits.Load() != 0 || rh.claudeProv.hits.Load() != 0 {
		t.Fatal("excluded non-chat endpoint reached upstream provider!")
	}
}

func TestRedTeam_FreeTasteAndPromoNoSlowLaneBypassAndDisputeRevocation(t *testing.T) {
	rh := newRedteamHarness(t, false)
	now := defaultRedteamPeakTime
	day := now.Format("2006-01-02")

	// 1. Exhausted free tier interactive TUI MUST hard-stop with 429 (NEVER unmetered slow lane!).
	rh.mr.HSet("bundle:{u-taste-full}:state", "req_day:"+day+":count", "80")
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:     "u-taste-full",
			Tier:        testTierFreeTaste,
			AuthMethod:  "tui_jwt",
			Surface:     "omega_tui",
			Interactive: true,
			ClientIP:    "73.162.10.5",
		}, true
	})
	rec := rh.postChat(`{"model":"glm-5.3-flash","max_tokens":128,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if rec.Code != http.StatusTooManyRequests {
		t.Fatalf("exhausted free_taste should hard-stop 429, got %d: %s", rec.Code, rec.Body.String())
	}

	// 2. Exhausted promo interactive TUI MUST hard-stop 429 (NEVER unmetered slow lane!).
	promoPeriod := catalog.BundlePeriodKey(now, true)
	rh.mr.HSet("bundle:{u-promo-full}:state", "spent:pool:oss:"+promoPeriod, "1000000000")
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:        "u-promo-full",
			Tier:           testTierB,
			IsPromo:        true,
			PromoExpiresAt: "2030-06-15T00:00:00Z",
			AuthMethod:     "tui_jwt",
			Surface:        "omega_tui",
			Interactive:    true,
			ClientIP:       "73.162.10.5",
		}, true
	})
	rec = rh.postChat(`{"model":"glm-5.3","max_tokens":128,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if rec.Code != http.StatusTooManyRequests {
		t.Fatalf("exhausted promo should hard-stop 429, got %d: %s", rec.Code, rec.Body.String())
	}

	// 3. Stripe charge.dispute.created revocation in {bundle_global}:revoked instantly blocks HTTP 403!
	if err := rh.quotaStore.RevokeBundle(context.Background(), "org-charged-back", "dp_stripe_999"); err != nil {
		t.Fatal(err)
	}
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:    "user-999",
			OrgID:      "org-charged-back",
			Tier:       testTierC,
			AuthMethod: "static_api_key",
		}, true
	})
	rec = rh.postChat(`{"model":"glm-5.3","max_tokens":128,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "bundle_revoked") {
		t.Fatalf("disputed org should be rejected 403 bundle_revoked, got %d: %s", rec.Code, rec.Body.String())
	}
	if rh.ossProv.hits.Load() != 0 {
		t.Fatal("revoked/exhausted request reached upstream!")
	}
}

func TestRedTeam_ToolsContextCapAndOmittedUsageFailSafeSettlement(t *testing.T) {
	rh := newRedteamHarness(t, false)
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:    "u-tools",
			Tier:       testTierA,
			AuthMethod: "static_api_key",
		}, true
	})

	// 1. Small message + huge req.Tools schema (> 128K tokens) MUST be rejected HTTP 400 bundle_context_exceeded!
	hugeDesc := strings.Repeat("tool_parameter_schema_description_padding ", 12000) // ~504KB => >160K tokens
	payload, _ := json.Marshal(map[string]any{
		"model":      "glm-5.3",
		"max_tokens": 128,
		"messages":   []map[string]any{{"role": "user", "content": "hi"}},
		"tools": []map[string]any{{
			"type": "function",
			"function": map[string]any{
				"name":        "giant_tool",
				"description": hugeDesc,
				"parameters":  map[string]any{"type": "object"},
			},
		}},
	})
	rec := rh.postChat(string(payload), nil)
	if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "bundle_context_exceeded") {
		t.Fatalf("huge tools schema bypassed 128K context cap! status=%d body=%s", rec.Code, rec.Body.String())
	}

	// 2. Upstream returns 200 OK with Usage == nil: finalizer MUST NOT settle $0!
	// Must settle conservative worst-case pre-flight hold and release concurrency/held cleanly.
	rh.ossProv.chatFn = func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		return &models.ChatCompletionResponse{
			ID: "no-usage", Object: "chat.completion", Model: req.Model,
			Choices: []models.Choice{{Index: 0, Message: models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)}, FinishReason: "stop"}},
			Usage:   nil, // upstream omitted usage!
		}, nil
	}
	rec = rh.postChat(`{"model":"glm-5.3","max_tokens":1000,"messages":[{"role":"user","content":"hello"}]}`, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 OK, got %d: %s", rec.Code, rec.Body.String())
	}
	now := defaultRedteamPeakTime
	periodKey := catalog.BundlePeriodKey(now, false)
	snap, err := rh.quotaStore.Snapshot(context.Background(), "u-tools", periodKey, "glm-5.3", catalog.BundleWeekTrancheKey(now, false), now.Format("2006-01-02"))
	if err != nil {
		t.Fatal(err)
	}
	// Hold for max_tokens=1000 on glm-5.3 ($4.40/M output) is >= 4,400 micros.
	if snap.ModelSpentMicros < 4_400 || snap.OSSPoolHeldUnits != 0 || snap.ModelHeldMicros != 0 || snap.PrimaryConcurrency != 0 {
		t.Fatalf("omitted-usage success settled $0 or leaked hold! snap=%+v", snap)
	}
}

func TestBundleUsage_SelfHostedDefaultGatedOff(t *testing.T) {
	// Self-hosted open-source default: IsHosted()==false AND routing.oss_bundle.enabled==false.
	// All 6 bundle endpoints MUST be unmounted (404) and bundle admission MUST stay completely off!
	cfg := config.DefaultConfig()
	cfg.Admin.Token = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = reg.Close() })
	srv := New(cfg, "", reg, pipeline.NewEngine(), nil, nil, nil, nil, nil, nil, nil, nil)

	authHeader := "Bearer " + cfg.Admin.Token
	for _, tc := range []struct {
		method string
		path   string
		body   string
	}{
		{http.MethodGet, "/v1/bundle/usage", ""},
		{http.MethodGet, "/-/bundle/usage?subject=u1", ""},
		{http.MethodGet, "/-/bundle/campaign-usage", ""},
		{http.MethodPost, "/-/bundle/freeze", `{"frozen":true}`},
		{http.MethodPost, "/-/bundle/campaign-limits", `{"promo_cap_usd":100000,"reason":"test"}`},
		{http.MethodGet, "/-/oss-routing/status", ""},
		{http.MethodPost, "/-/oss-routing/mode", `{"mode":"hybrid"}`},
	} {
		req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(tc.body))
		req.Header.Set("Authorization", authHeader)
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		if rec.Code != http.StatusNotFound {
			t.Errorf("self-hosted %s %s: status=%d want 404; body=%s", tc.method, tc.path, rec.Code, rec.Body.String())
		}
	}
	if srv.handlers.bundleEnabled {
		t.Fatal("self-hosted default unexpectedly enabled bundle admission")
	}
}

func TestBundleUsage_LiveReadbackSurfacesClockResetsAndHeaders(t *testing.T) {
	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	var clockMu sync.Mutex
	cur := time.Date(2028, 3, 9, 20, 0, 0, 0, time.UTC) // Thursday 20:00Z (week starts Monday 2028-03-06, resets Monday 2028-03-13)
	mr.SetTime(cur)
	nowFn := func() time.Time {
		clockMu.Lock()
		defer clockMu.Unlock()
		return cur
	}
	advanceClock := func(d time.Duration) {
		clockMu.Lock()
		cur = cur.Add(d)
		mr.SetTime(cur)
		clockMu.Unlock()
	}

	const adminTok = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
	const callerKey = "sk-bundle-caller-live-1234567890"
	const callerConsoleKey = "sk-bundle-caller-console-1234567890"
	const callerEvalKey = "sk-bundle-caller-eval-1234567890"
	const victimKey = "sk-bundle-victim-live-0987654321"
	const nonBundleKey = "sk-plain-nonbundle-1234567890"

	cfg := config.DefaultConfig()
	cfg.Admin.Token = adminTok
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:    "caller-tier-a-tui",
			Key:     callerKey,
			KeyType: "byok",
			Metadata: map[string]string{
				"org_id":         "org-live",
				"user_id":        "user-live",
				"bundle_tier":    "tier_a",
				"bundle_surface": "omega_tui",
			},
		},
		{
			Name:    "caller-tier-a-console",
			Key:     callerConsoleKey,
			KeyType: "byok",
			Metadata: map[string]string{
				"org_id":         "org-live",
				"user_id":        "user-live",
				"bundle_tier":    "tier_a",
				"bundle_surface": "omega_console",
			},
		},
		{
			Name:    "caller-tier-a-eval",
			Key:     callerEvalKey,
			KeyType: "byok",
			Metadata: map[string]string{
				"org_id":         "org-live",
				"user_id":        "user-live",
				"bundle_tier":    "tier_a",
				"bundle_surface": "omega_eval",
			},
		},
		{
			Name:    "victim-tier-c",
			Key:     victimKey,
			KeyType: "byok",
			Metadata: map[string]string{
				"org_id":      "org-victim",
				"user_id":     "user-victim",
				"bundle_tier": "tier_c",
			},
		},
		{
			Name:    "plain-byok",
			Key:     nonBundleKey,
			KeyType: "byok",
			Metadata: map[string]string{
				"org_id": "org-plain",
			},
		},
	}
	cfg.Routing.OSSBundle = config.OSSBundleConfig{
		Enabled:             true,
		Mode:                "serverless",
		PromoCampaignCapUSD: 10000,
		TasteCampaignCapUSD: 2000,
		TasteDailyCapUSD:    100,
		PromoExpiresAt:      "2030-06-15T00:00:00Z",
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
	ossProv := &mockBundleProvider{id: "parasail", providerType: "parasail"}
	ossProv.chatFn = func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		// Deterministic large usage at verified Dec 31, 2026 rates:
		// On glm-5.3 ($1.40/$4.40): 500,000 prompt ($0.70) + 1,000,000 completion ($4.40) = $5.10 (5,100,000 micros)
		// On glm-5.3-flash ($0.15/$0.50): 1,000,000 prompt ($0.15) + 1,000,000 completion ($0.50) = $0.65 (650,000 micros)
		pt, ct := 500_000, 1_000_000
		if req.Model == "glm-5.3-flash" {
			pt, ct = 1_000_000, 1_000_000
		}
		return &models.ChatCompletionResponse{
			ID:      "chatcmpl-live",
			Object:  "chat.completion",
			Created: nowFn().Unix(),
			Model:   req.Model,
			Choices: []models.Choice{{Index: 0, Message: models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)}, FinishReason: "stop"}},
			Usage:   &models.Usage{PromptTokens: pt, CompletionTokens: ct, TotalTokens: pt + ct},
		}, nil
	}
	reg.RegisterProvider("parasail", ossProv, []string{"glm-5.3", "glm-5.3-flash"})

	ks := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", reg, pipeline.NewEngine(), ks, nil, nil, nil, nil, nil, nil, rc)
	// Inject deterministic test clock on the server's BundleQuotaStore.
	srv.SetBundleQuotaStore(redisstate.NewBundleQuotaStore(rc, cfg.Redis.Prefix, redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 nowFn,
	}))

	postAs := func(apiKey, model, surface string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(
			`{"model":"`+model+`","max_tokens":1000,"messages":[{"role":"user","content":"hi"}]}`,
		))
		req.Header.Set("Authorization", "Bearer "+apiKey)
		req.Header.Set("Content-Type", "application/json")
		if surface != "" {
			req.Header.Set("X-Omega-Surface", surface)
		}
		req.RemoteAddr = "73.162.10.5:54321"
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}

	// 1. Send 3 requests across server-minted omega_tui, omega_console, omega_eval credentials for seat org-live:user-live!
	r1 := postAs(callerKey, "glm-5.3", "")
	if r1.Code != http.StatusOK {
		t.Fatalf("r1 status=%d body=%s", r1.Code, r1.Body.String())
	}
	// Verify live 200 OK bundle response headers!
	if got := r1.Header().Get("X-Omega-Bundle-Tier"); got != "tier_a" {
		t.Errorf("X-Omega-Bundle-Tier = %q, want tier_a", got)
	}
	if got := r1.Header().Get("X-Omega-Bundle-Funding"); got != "oss_bundle" {
		t.Errorf("X-Omega-Bundle-Funding = %q, want oss_bundle", got)
	}
	if got := r1.Header().Get("X-Omega-Bundle-5h-Pct"); got == "" || got == "0" {
		t.Errorf("X-Omega-Bundle-5h-Pct = %q, want non-zero post-settlement pct", got)
	}
	if got := r1.Header().Get("X-Omega-Bundle-5h-Reset"); got != "2028-03-10T01:00:00Z" {
		t.Errorf("X-Omega-Bundle-5h-Reset = %q, want 2028-03-10T01:00:00Z", got)
	}
	if got := r1.Header().Get("X-Omega-Bundle-Weekly-Pct"); got == "" || got == "0" {
		t.Errorf("X-Omega-Bundle-Weekly-Pct = %q, want non-zero post-settlement pct", got)
	}
	if got := r1.Header().Get("X-Omega-Bundle-Weekly-Reset"); got != "2028-03-13T00:00:00Z" {
		t.Errorf("X-Omega-Bundle-Weekly-Reset = %q, want 2028-03-13T00:00:00Z", got)
	}

	if r2 := postAs(callerConsoleKey, "glm-5.3-flash", ""); r2.Code != http.StatusOK {
		t.Fatalf("r2 status=%d body=%s", r2.Code, r2.Body.String())
	}
	if r3 := postAs(callerEvalKey, "glm-5.3-flash", ""); r3.Code != http.StatusOK {
		t.Fatalf("r3 status=%d body=%s", r3.Code, r3.Body.String())
	}

	// 2. Verify GET /v1/bundle/usage returns live shared-pool 5h, weekly, per-model, per-surface AND ignores spoofing params!
	usageReq := httptest.NewRequest(http.MethodGet, "/v1/bundle/usage?subject=user-victim&org_id=org-victim&tier=tier_c&promo=true", nil)
	usageReq.Header.Set("Authorization", "Bearer "+callerKey)
	usageRec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(usageRec, usageReq)
	if usageRec.Code != http.StatusOK {
		t.Fatalf("GET /v1/bundle/usage status=%d body=%s", usageRec.Code, usageRec.Body.String())
	}
	var body BundleUsageResponse
	if err := json.Unmarshal(usageRec.Body.Bytes(), &body); err != nil {
		t.Fatalf("unmarshal /v1/bundle/usage: %v", err)
	}
	if body.SchemaVersion != "omega-bundle-status/v1" || body.PoolMode != "shared_weighted" || body.Scope != "per_seat" ||
		body.Subject != "org-live:user-live" || body.OrgID != "org-live" || body.PlanTier != "tier_a" || body.PromoActive {
		t.Fatalf("anti-spoofing or schema contract mismatch: %+v", body)
	}
	// Shared pool units: 5.10/50 (10.2% = 102,000,000) + 0.65/25 * 2 (5.2% = 52,000,000) = 154,000,000 units!
	if body.Window5hUsedUnits <= 0 || body.WindowWeeklyUsedUnits != body.Window5hUsedUnits || body.OSSPoolUsedUnits != body.Window5hUsedUnits {
		t.Fatalf("shared pool units mismatch: 5h=%d weekly=%d oss=%d", body.Window5hUsedUnits, body.WindowWeeklyUsedUnits, body.OSSPoolUsedUnits)
	}
	if body.Window5hPct == nil || *body.Window5hPct <= 0 || body.WindowWeeklyPct == nil || *body.WindowWeeklyPct <= 0 {
		t.Fatalf("expected positive 5h & weekly pcts, got 5h=%v weekly=%v", body.Window5hPct, body.WindowWeeklyPct)
	}
	if body.UsedMicrosByModel["glm-5.3"] != 5_100_000 || body.UsedMicrosByModel["glm-5.3-flash"] != 1_300_000 {
		t.Fatalf("used_micros_by_model mismatch: %+v", body.UsedMicrosByModel)
	}
	if body.BySurface[redisstate.SurfaceOmegaTUI] != (redisstate.BundleSurfaceUsage{SpentMicros: 5_100_000, Requests: 1}) ||
		body.BySurface[redisstate.SurfaceOmegaConsole] != (redisstate.BundleSurfaceUsage{SpentMicros: 650_000, Requests: 1}) ||
		body.BySurface[redisstate.SurfaceOmegaEval] != (redisstate.BundleSurfaceUsage{SpentMicros: 650_000, Requests: 1}) {
		t.Fatalf("by_surface mismatch: %+v", body.BySurface)
	}
	if !body.ZDRVerified || len(body.ModelPools) == 0 || len(body.ModelTierBadges) == 0 {
		t.Fatalf("missing managed-client contract fields: zdr=%v pools=%d badges=%v", body.ZDRVerified, len(body.ModelPools), body.ModelTierBadges)
	}

	// 3. Verify admin GET /-/bundle/usage and GET /-/bundle/campaign-usage!
	adminUsageReq := httptest.NewRequest(http.MethodGet, "/-/bundle/usage?org_id=org-live&user_id=user-live&tier=tier_a", nil)
	adminUsageReq.Header.Set("Authorization", "Bearer "+adminTok)
	adminUsageRec := httptest.NewRecorder()
	srv.adminRouter.ServeHTTP(adminUsageRec, adminUsageReq)
	if adminUsageRec.Code != http.StatusOK {
		t.Fatalf("GET /-/bundle/usage status=%d body=%s", adminUsageRec.Code, adminUsageRec.Body.String())
	}
	var adminBody BundleUsageResponse
	if err := json.Unmarshal(adminUsageRec.Body.Bytes(), &adminBody); err != nil {
		t.Fatal(err)
	}
	if adminBody.OSSPoolUsedUnits != body.OSSPoolUsedUnits || adminBody.BySurface[redisstate.SurfaceOmegaEval].Requests != 1 {
		t.Fatalf("admin usage mismatch: %+v", adminBody)
	}

	campReq := httptest.NewRequest(http.MethodGet, "/-/bundle/campaign-usage", nil)
	campReq.Header.Set("Authorization", "Bearer "+adminTok)
	campRec := httptest.NewRecorder()
	srv.adminRouter.ServeHTTP(campRec, campReq)
	if campRec.Code != http.StatusOK {
		t.Fatalf("GET /-/bundle/campaign-usage status=%d body=%s", campRec.Code, campRec.Body.String())
	}
	var campBody redisstate.BundleCampaignUsageSnapshot
	if err := json.Unmarshal(campRec.Body.Bytes(), &campBody); err != nil {
		t.Fatal(err)
	}
	if campBody.PromoCapMicros != 10_000_000_000 || campBody.TasteCapMicros != 2_000_000_000 || campBody.TasteDayCapMicros != 100_000_000 {
		t.Fatalf("campaign usage caps mismatch: %+v", campBody)
	}

	// 4. Advance clock >5h (still within the same week-2028-03-06):
	//    window_5h_pct MUST reset to 0 while window_weekly_pct persists!
	advanceClock(5*time.Hour + time.Minute) // 2028-03-10 01:01:00Z
	usageReq2 := httptest.NewRequest(http.MethodGet, "/v1/bundle/usage", nil)
	usageReq2.Header.Set("Authorization", "Bearer "+callerKey)
	usageRec2 := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(usageRec2, usageReq2)
	if usageRec2.Code != http.StatusOK {
		t.Fatalf("GET /v1/bundle/usage after 5h: %d %s", usageRec2.Code, usageRec2.Body.String())
	}
	var bodyAfter5h BundleUsageResponse
	if err := json.Unmarshal(usageRec2.Body.Bytes(), &bodyAfter5h); err != nil {
		t.Fatal(err)
	}
	if bodyAfter5h.Window5hUsedUnits != 0 || bodyAfter5h.Window5hPct == nil || *bodyAfter5h.Window5hPct != 0 {
		t.Fatalf("5h window did not reset to 0 after >5h: used=%d pct=%v", bodyAfter5h.Window5hUsedUnits, bodyAfter5h.Window5hPct)
	}
	if bodyAfter5h.WindowWeeklyUsedUnits != body.OSSPoolUsedUnits || bodyAfter5h.WindowWeeklyPct == nil || *bodyAfter5h.WindowWeeklyPct <= 0 {
		t.Fatalf("weekly window did not persist after >5h: used=%d pct=%v", bodyAfter5h.WindowWeeklyUsedUnits, bodyAfter5h.WindowWeeklyPct)
	}

	// 5. Advance clock past weekly boundary (Monday 2028-03-13 00:00Z):
	//    window_weekly_pct MUST reset to 0!
	advanceClock(72 * time.Hour) // 2028-03-13 01:01:00Z -> week-2028-03-13
	usageReq3 := httptest.NewRequest(http.MethodGet, "/v1/bundle/usage", nil)
	usageReq3.Header.Set("Authorization", "Bearer "+callerKey)
	usageRec3 := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(usageRec3, usageReq3)
	if usageRec3.Code != http.StatusOK {
		t.Fatalf("GET /v1/bundle/usage after week boundary: %d %s", usageRec3.Code, usageRec3.Body.String())
	}
	var bodyNextWeek BundleUsageResponse
	if err := json.Unmarshal(usageRec3.Body.Bytes(), &bodyNextWeek); err != nil {
		t.Fatal(err)
	}
	if bodyNextWeek.WindowWeeklyUsedUnits != 0 || bodyNextWeek.WindowWeeklyPct == nil || *bodyNextWeek.WindowWeeklyPct != 0 ||
		bodyNextWeek.WindowWeeklyKey != "week-2028-03-13:paid" || bodyNextWeek.WindowWeeklyResetsAt != "2028-03-20T00:00:00Z" {
		t.Fatalf("weekly window did not reset on new week: %+v", bodyNextWeek)
	}

	// 6. Auth checks: unauthenticated -> 401; non-bundle key -> 403; admin routes without token -> 401.
	noAuthRec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(noAuthRec, httptest.NewRequest(http.MethodGet, "/v1/bundle/usage", nil))
	if noAuthRec.Code != http.StatusUnauthorized {
		t.Fatalf("unauthenticated /v1/bundle/usage: status=%d want 401", noAuthRec.Code)
	}
	plainReq := httptest.NewRequest(http.MethodGet, "/v1/bundle/usage", nil)
	plainReq.Header.Set("Authorization", "Bearer "+nonBundleKey)
	plainRec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(plainRec, plainReq)
	if plainRec.Code != http.StatusForbidden {
		t.Fatalf("non-bundle key /v1/bundle/usage: status=%d want 403; body=%s", plainRec.Code, plainRec.Body.String())
	}
	for _, path := range []string{"/-/bundle/usage?subject=user-live", "/-/bundle/campaign-usage"} {
		rec := httptest.NewRecorder()
		srv.adminRouter.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
		if rec.Code != http.StatusUnauthorized && rec.Code != http.StatusForbidden {
			t.Fatalf("unauthenticated admin %s: status=%d want 401/403", path, rec.Code)
		}
	}

	// 7. Fail-closed 503 when Redis shuts down (zero secret/address leaks!).
	redisAddr := mr.Addr()
	mr.Close()
	for _, tc := range []struct {
		name  string
		path  string
		token string
		admin bool
	}{
		{"caller_usage", "/v1/bundle/usage", callerKey, false},
		{"admin_usage", "/-/bundle/usage?subject=user-live&tier=tier_a", adminTok, true},
		{"admin_campaign", "/-/bundle/campaign-usage", adminTok, true},
	} {
		req := httptest.NewRequest(http.MethodGet, tc.path, nil)
		req.Header.Set("Authorization", "Bearer "+tc.token)
		rec := httptest.NewRecorder()
		if tc.admin {
			srv.adminRouter.ServeHTTP(rec, req)
		} else {
			srv.httpServer.Handler.ServeHTTP(rec, req)
		}
		if rec.Code != http.StatusServiceUnavailable {
			t.Fatalf("%s when Redis down: status=%d want 503; body=%s", tc.name, rec.Code, rec.Body.String())
		}
		if !strings.Contains(rec.Body.String(), "bundle_quota_unavailable") {
			t.Fatalf("%s missing bundle_quota_unavailable: %s", tc.name, rec.Body.String())
		}
		if strings.Contains(rec.Body.String(), redisAddr) {
			t.Fatalf("%s leaked Redis address in error body: %s", tc.name, rec.Body.String())
		}
	}
}

func TestBundleUsage_429WindowExhaustionHeadersAndRetryAfter(t *testing.T) {
	rh := newRedteamHarness(t, false)
	cur := time.Date(2028, 1, 7, 22, 0, 0, 0, time.UTC)
	rh.mr.SetTime(cur)
	rh.quotaStore = redisstate.NewBundleQuotaStore(rh.redisClient, "", redisstate.BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	})
	rh.handlers.SetBundleQuotaStore(rh.quotaStore)

	// 1. 5h window exhaustion on tier_a shared pool (25% = 250_000_000 units):
	//    Seed a live 5h entry from 1h ago (21:00Z -> resets 02:00Z = 4h = 14400s from 22:00Z).
	entryTsMs := cur.Add(-time.Hour).UnixMilli()
	win5hFullStr := strconv.FormatInt(250_000_000, 10)
	rh.mr.HSet("bundle:{u-5h-full}:state", "win5h_pool:oss:paid", win5hFullStr)
	rh.mr.HSet("bundle:{u-5h-full}:state", "spent:pool:oss:2028-01:paid", win5hFullStr)
	rh.mr.HSet("bundle:{u-5h-full}:state", "spent:week:week-2028-01-03:paid:pool:oss", win5hFullStr)
	_, _ = rh.mr.ZAdd("bundle:{u-5h-full}:win5h_idx", float64(entryTsMs), "seed-5h-1")
	rh.mr.HSet("bundle:{u-5h-full}:win5h_rec", "seed-5h-1", `{"scope":"oss","epoch":"paid","units":`+win5hFullStr+`,"reqs":1}`)

	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{Subject: "u-5h-full", Tier: testTierA, AuthMethod: "static_api_key"}, true
	})

	rec5h := rh.postChat(`{"model":"glm-5.3","max_tokens":500,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if rec5h.Code != http.StatusTooManyRequests || !strings.Contains(rec5h.Body.String(), "window_5h_exhausted") {
		t.Fatalf("expected 429 window_5h_exhausted, got %d: %s", rec5h.Code, rec5h.Body.String())
	}
	if got := rec5h.Header().Get("X-Omega-Bundle-Tier"); got != "tier_a" {
		t.Errorf("429 X-Omega-Bundle-Tier = %q, want tier_a", got)
	}
	if got := rec5h.Header().Get("X-Omega-Bundle-5h-Pct"); got != "100" {
		t.Errorf("429 X-Omega-Bundle-5h-Pct = %q, want 100", got)
	}
	if got := rec5h.Header().Get("X-Omega-Bundle-5h-Reset"); got != "2028-01-08T02:00:00Z" {
		t.Errorf("429 X-Omega-Bundle-5h-Reset = %q, want 2028-01-08T02:00:00Z", got)
	}
	if got := rec5h.Header().Get("X-Omega-Bundle-Weekly-Reset"); got != "2028-01-10T00:00:00Z" {
		t.Errorf("429 X-Omega-Bundle-Weekly-Reset = %q, want 2028-01-10T00:00:00Z", got)
	}
	retry5h, err := strconv.Atoi(rec5h.Header().Get("Retry-After"))
	if err != nil || retry5h != 14400 {
		t.Errorf("429 5h Retry-After = %q (err=%v), want 14400", rec5h.Header().Get("Retry-After"), err)
	}

	// 2. Weekly tranche exhaustion on promo tier via operator-configured promo_tranches (50% = 500,000,000 units; window-1 day 7 22:00Z -> resets day 8 00:00Z = 7200s):
	rh.handlers.bundlePolicies.SetPromoTranches([]catalog.BundlePromoTranche{
		{
			ID:    "promo-window-1",
			Start: time.Date(2028, 1, 1, 0, 0, 0, 0, time.UTC),
			End:   time.Date(2028, 1, 8, 0, 0, 0, 0, time.UTC),
		},
	})
	weeklyFullStr := strconv.FormatInt(500_000_000, 10)
	rh.mr.HSet("bundle:{u-wk-full}:state", "spent:week:promo-window-1:promo:pool:oss", weeklyFullStr)
	rh.mr.HSet("bundle:{u-wk-full}:state", "spent:pool:oss:2028-01:promo", weeklyFullStr)
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:        "u-wk-full",
			Tier:           testTierB,
			IsPromo:        true,
			PromoExpiresAt: "2028-01-08T00:00:00Z",
			AuthMethod:     "tui_jwt",
			Surface:        "omega_tui",
			Interactive:    true,
			ClientIP:       "73.162.10.5",
		}, true
	})
	recWk := rh.postChat(`{"model":"glm-5.3","max_tokens":500,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if recWk.Code != http.StatusTooManyRequests || !strings.Contains(recWk.Body.String(), "window_weekly_exhausted") {
		t.Fatalf("expected 429 window_weekly_exhausted, got %d: %s", recWk.Code, recWk.Body.String())
	}
	if got := recWk.Header().Get("X-Omega-Bundle-Weekly-Pct"); got != "100" {
		t.Errorf("429 X-Omega-Bundle-Weekly-Pct = %q, want 100", got)
	}
	if got := recWk.Header().Get("X-Omega-Bundle-Weekly-Reset"); got != "2028-01-08T00:00:00Z" {
		t.Errorf("429 X-Omega-Bundle-Weekly-Reset = %q, want 2028-01-08T00:00:00Z", got)
	}
	retryWk, err := strconv.Atoi(recWk.Header().Get("Retry-After"))
	if err != nil || retryWk != 7200 {
		t.Errorf("429 weekly Retry-After = %q (err=%v), want 7200", recWk.Header().Get("Retry-After"), err)
	}

	// 3. Daily request exhaustion on free tier (day 7 22:00Z -> next UTC midnight = 7200s):
	rh.mr.HSet("bundle:{u-day-full}:state", "req_day:2028-01-07:count", "80")
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{
			Subject:     "u-day-full",
			Tier:        testTierFreeTaste,
			AuthMethod:  "tui_jwt",
			Surface:     "omega_tui",
			Interactive: true,
			ClientIP:    "73.162.10.5",
		}, true
	})
	recDay := rh.postChat(`{"model":"glm-5.3-flash","max_tokens":128,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if recDay.Code != http.StatusTooManyRequests || !strings.Contains(recDay.Body.String(), "daily_requests_exhausted") {
		t.Fatalf("expected 429 daily_requests_exhausted, got %d: %s", recDay.Code, recDay.Body.String())
	}
	retryDay, err := strconv.Atoi(recDay.Header().Get("Retry-After"))
	if err != nil || retryDay != 7200 {
		t.Errorf("429 daily Retry-After = %q (err=%v), want 7200", recDay.Header().Get("Retry-After"), err)
	}
}

func TestBundleUsage_UnconfiguredTierFailClosedAndUncapped5hNull(t *testing.T) {
	rh := newRedteamHarness(t, false)

	// 1. Nil policy catalog MUST fail closed HTTP 503 bundle_tier_unconfigured!
	rh.handlers.SetBundlePolicyRegistry(nil)
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{Subject: "u-unconf", Tier: testTierA, AuthMethod: "static_api_key"}, true
	})
	rec := rh.postChat(`{"model":"glm-5.3","max_tokens":128,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if rec.Code != http.StatusServiceUnavailable || !strings.Contains(rec.Body.String(), "bundle_tier_unconfigured") {
		t.Fatalf("nil policy registry should fail closed 503, got %d: %s", rec.Code, rec.Body.String())
	}

	// 2. Unknown tier not present in configured catalog MUST fail closed HTTP 403 unknown_bundle_tier!
	rh.handlers.SetBundlePolicyRegistry(buildBundlePolicyRegistry(config.OSSBundleConfig{Tiers: testBundleTierConfigs()}))
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{Subject: "u-bogus", Tier: "unconfigured_tier", AuthMethod: "static_api_key"}, true
	})
	rec2 := rh.postChat(`{"model":"glm-5.3","max_tokens":128,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if rec2.Code != http.StatusForbidden || !strings.Contains(rec2.Body.String(), "unknown_bundle_tier") {
		t.Fatalf("unknown tier should fail closed 403, got %d: %s", rec2.Code, rec2.Body.String())
	}

	// 3. Paid tier with no 5h cap (tier_b paid): 200 OK omits X-Omega-Bundle-5h-Pct
	//    while emitting X-Omega-Bundle-Weekly-Pct & X-Omega-Bundle-Weekly-Reset,
	//    and UsageSnapshot returns window_5h_pct == nil (JSON null).
	rh.handlers.SetBundleResolver(func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
		return BundleEntitlement{Subject: "u-paid20", Tier: testTierB, AuthMethod: "static_api_key"}, true
	})
	rec3 := rh.postChat(`{"model":"glm-5.3","max_tokens":256,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if rec3.Code != http.StatusOK {
		t.Fatalf("paid tier_b chat failed: %d %s", rec3.Code, rec3.Body.String())
	}
	if rec3.Header().Get("X-Omega-Bundle-5h-Pct") != "" {
		t.Errorf("uncapped 5h tier should omit X-Omega-Bundle-5h-Pct, got %q", rec3.Header().Get("X-Omega-Bundle-5h-Pct"))
	}
	if rec3.Header().Get("X-Omega-Bundle-Weekly-Pct") == "" || rec3.Header().Get("X-Omega-Bundle-Weekly-Reset") == "" {
		t.Errorf("paid tier_b missing weekly headers: pct=%q reset=%q",
			rec3.Header().Get("X-Omega-Bundle-Weekly-Pct"), rec3.Header().Get("X-Omega-Bundle-Weekly-Reset"))
	}
	snap, err := rh.quotaStore.UsageSnapshot(context.Background(), redisstate.BundleUsageQuery{
		Subject:                 "u-paid20",
		OSSPoolWin5hLimitUnits:  0,
		OSSPoolWeeklyLimitUnits: 500_000_000,
	})
	if err != nil {
		t.Fatal(err)
	}
	rawJSON, err := json.Marshal(snap)
	if err != nil {
		t.Fatal(err)
	}
	if snap.Window5hPct != nil || !strings.Contains(string(rawJSON), `"window_5h_pct":null`) {
		t.Fatalf("expected window_5h_pct:null for uncapped tier, got %s", string(rawJSON))
	}
}
