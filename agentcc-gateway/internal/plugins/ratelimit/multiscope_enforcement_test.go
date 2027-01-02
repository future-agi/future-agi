package ratelimit_test

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestMultiScope_AllFourMetricsAcrossAllFiveRequestScopes(t *testing.T) {
	ctx := context.Background()
	tenants := tenant.NewStore()
	tenants.Set("org-multi", &tenant.OrgConfig{
		RateLimiting: &tenant.RateLimitConfig{
			Enabled:             true,
			DefaultOutputTokens: 50, // each call has to fit first
			GlobalRPM:           20,
			GlobalTPM:           50000,
			GlobalRPS:           20,
			GlobalMaxConcurrent: 10,
			Defaults: &tenant.RateLimitDefaults{
				Team:  &tenant.RateLimitBucket{RPM: 10, TPM: 20000, RPS: 10, MaxConcurrent: 5},
				Key:   &tenant.RateLimitBucket{RPM: 10, TPM: 20000, RPS: 10, MaxConcurrent: 5},
				User:  &tenant.RateLimitBucket{RPM: 10, TPM: 20000, RPS: 10, MaxConcurrent: 5},
				Model: &tenant.RateLimitBucket{RPM: 10, TPM: 20000, RPS: 10, MaxConcurrent: 5},
			},
			Teams: map[string]*tenant.RateLimitBucket{
				"team-alpha": {RPM: 1, RPS: 5, TPM: 20000, MaxConcurrent: 5},
			},
			Keys: map[string]*tenant.RateLimitBucket{
				"key-tight-rps": {RPS: 1, RPM: 10},
			},
			Users: map[string]*tenant.RateLimitBucket{
				"user-tight-conc": {MaxConcurrent: 1},
			},
			Models: map[string]*tenant.RateLimitBucket{
				"gpt-tight-tpm": {TPM: 200},
			},
		},
	})

	limiter := ratelimitplugin.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	reg := metrics.NewRegistry()
	p := ratelimitplugin.New(config.RateLimitConfig{Enabled: true}, nil, limiter)
	t.Cleanup(p.Stop)
	p.SetTenantStore(tenants)
	p.SetMetrics(reg)

	makeRC := func(team, keyID, keyName, user, model string, maxTok int) *models.RequestContext {
		rc := models.AcquireRequestContext()
		t.Cleanup(rc.Release)
		rc.Metadata["org_id"] = "org-multi"
		rc.Metadata["key_org_id"] = "org-multi"
		rc.Metadata["key_team"] = team
		rc.Metadata["auth_key_id"] = keyID
		rc.Metadata["auth_key_name"] = keyName
		rc.UserID = user
		rc.Model = model
		mt := maxTok
		rc.Request = &models.ChatCompletionRequest{
			Model:     model,
			MaxTokens: &mt,
			Messages:  []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
		}
		return rc
	}

	// 1. Team RPM refusal with exact x-agentcc-ratelimit-scope header & metadata.
	rc1 := makeRC("team-alpha", "k1", "k1", "u1", "gpt-4o", 50)
	if res := p.ProcessRequest(ctx, rc1); res.Error != nil {
		t.Fatalf("team-alpha #1 refused: %v", res.Error)
	}
	p.ProcessResponse(ctx, rc1)

	rc2 := makeRC("team-alpha", "k2", "k2", "u2", "gpt-4o", 50)
	res := p.ProcessRequest(ctx, rc2)
	if res.Error == nil || res.Error.Status != http.StatusTooManyRequests {
		t.Fatalf("team-alpha #2: got %v, want 429", res.Error)
	}
	if got := res.Error.Headers["x-agentcc-ratelimit-scope"]; got != "team:team-alpha" {
		t.Errorf("team refusal scope header = %q, want team:team-alpha", got)
	}
	if rc2.Metadata["ratelimit_scope"] != "team:team-alpha" || rc2.Metadata["ratelimit_dimension"] != "rpm" {
		t.Errorf("rejection metadata = (%q, %q), want (team:team-alpha, rpm)", rc2.Metadata["ratelimit_scope"], rc2.Metadata["ratelimit_dimension"])
	}

	// 2. Key override matched by auth_key_name enforcing 1s RPS and emitting RPS headers.
	rcKey1 := makeRC("team-beta", "key_id_99", "key-tight-rps", "u1", "gpt-4o", 50)
	if res := p.ProcessRequest(ctx, rcKey1); res.Error != nil {
		t.Fatalf("key-tight-rps #1 refused: %v", res.Error)
	}
	hdrs := headerMap(rcKey1)
	if hdrs["x-ratelimit-limit-rps"] != "1" || hdrs["x-ratelimit-remaining-rps"] != "0" {
		t.Errorf("RPS headers = limit:%q rem:%q, want 1/0", hdrs["x-ratelimit-limit-rps"], hdrs["x-ratelimit-remaining-rps"])
	}
	if hdrs["x-ratelimit-limit-concurrency"] == "" {
		t.Errorf("missing x-ratelimit-limit-concurrency header on admitted request: %v", hdrs)
	}
	p.ProcessResponse(ctx, rcKey1)

	rcKey2 := makeRC("team-beta", "key_id_99", "key-tight-rps", "u1", "gpt-4o", 50)
	res = p.ProcessRequest(ctx, rcKey2)
	if res.Error == nil || res.Error.Headers["x-agentcc-ratelimit-scope"] != "key:key_id_99" {
		t.Fatalf("key-tight-rps #2: got %+v, want 429 on key:key_id_99", res.Error)
	}
	if meta, ok := res.Error.Metadata.(map[string]any); !ok || meta["dimension"] != "rps" {
		t.Errorf("key RPS error metadata = %#v, want dimension=rps", res.Error.Metadata)
	}

	// 3. User concurrency limit holds slot until ProcessResponse releases it.
	rcUser1 := makeRC("team-beta", "k3", "k3", "user-tight-conc", "gpt-4o", 50)
	if res := p.ProcessRequest(ctx, rcUser1); res.Error != nil {
		t.Fatalf("user-tight-conc #1 refused: %v", res.Error)
	}
	rcUser2 := makeRC("team-beta", "k4", "k4", "user-tight-conc", "gpt-4o", 50)
	res = p.ProcessRequest(ctx, rcUser2)
	if res.Error == nil || res.Error.Headers["x-agentcc-ratelimit-scope"] != "user:user-tight-conc" {
		t.Fatalf("user-tight-conc #2 while #1 in-flight: got %+v, want 429 on user:user-tight-conc", res.Error)
	}
	if res.Error.Code != "concurrency_limit_exceeded" {
		t.Errorf("user concurrency 429 code = %q, want concurrency_limit_exceeded", res.Error.Code)
	}
	if res.Error.Headers["x-ratelimit-limit-concurrency"] != "1" {
		t.Errorf("concurrency 429 header = %q, want 1", res.Error.Headers["x-ratelimit-limit-concurrency"])
	}
	p.ProcessResponse(ctx, rcUser1)

	rcUser3 := makeRC("team-beta", "k4", "k4", "user-tight-conc", "gpt-4o", 50)
	if res := p.ProcessRequest(ctx, rcUser3); res.Error != nil {
		t.Fatalf("user-tight-conc #3 after release refused: %v", res.Error)
	}
	p.ProcessResponse(ctx, rcUser3)

	// 4. Model strict TPM rejects oversized estimate before touching upstream
	//    as non-retryable (no Retry-After) and Retryer.ShouldRetry must return false.
	rcModel := makeRC("team-beta", "k5", "k5", "u9", "gpt-tight-tpm", 250)
	res = p.ProcessRequest(ctx, rcModel)
	if res.Error == nil || res.Error.Headers["x-agentcc-ratelimit-scope"] != "model:gpt-tight-tpm" {
		t.Fatalf("gpt-tight-tpm oversized: got %+v, want 429 on model:gpt-tight-tpm", res.Error)
	}
	if res.Error.RetryAfterSec != 0 || res.Error.RetryAfter != "" {
		t.Errorf("oversized single-request TPM refusal must omit Retry-After, got sec=%d str=%q", res.Error.RetryAfterSec, res.Error.RetryAfter)
	}
	if !strings.Contains(res.Error.Message, "exceed the configured TPM limit") {
		t.Errorf("oversized TPM message = %q, want non-retryable explanation", res.Error.Message)
	}
	if meta, ok := res.Error.Metadata.(map[string]any); !ok || meta["dimension"] != "tpm" || meta["retryable"] != false {
		t.Errorf("model TPM error metadata = %#v, want dimension=tpm and retryable=false", res.Error.Metadata)
	}
	retryer := routing.NewRetryer(config.RetryConfig{Enabled: true, MaxRetries: 2, OnStatusCodes: []int{429, 500, 502}})
	if retryer.ShouldRetry(res.Error) {
		t.Errorf("Retryer.ShouldRetry returned true for gateway-local rate-limit 429")
	}

	// Verify BYOK provider fallback label collapses arbitrary tenant provider IDs to "org_provider".
	p.RecordProviderFallback("tenant-arbitrary-provider-999", "rpm", true)
	p.RecordProviderFallback("openai", "tpm", false)

	// 5. Prometheus metrics scrape includes rejection counters, bounded provider labels, active leases = 0 + local fallback = 1.
	rendered := reg.Render()
	if strings.Contains(rendered, "tenant-arbitrary-provider-999") {
		t.Errorf("Prometheus metrics leaked unbounded tenant provider ID:\n%s", rendered)
	}
	for _, want := range []string{
		`agentcc_ratelimit_rejections_total{dimension="rpm",scope="team"} 1`,
		`agentcc_ratelimit_rejections_total{dimension="rps",scope="key"} 1`,
		`agentcc_ratelimit_rejections_total{dimension="concurrency",scope="user"} 1`,
		`agentcc_ratelimit_rejections_total{dimension="tpm",scope="model"} 1`,
		`agentcc_ratelimit_provider_fallback_total{dimension="rpm",provider="org_provider"} 1`,
		`agentcc_ratelimit_provider_fallback_total{dimension="tpm",provider="openai"} 1`,
		`agentcc_ratelimit_active_leases 0`,
		`agentcc_ratelimit_local_fallback 1`,
	} {
		if !strings.Contains(rendered, want) {
			t.Errorf("prometheus metrics missing %q\nrendered:\n%s", want, rendered)
		}
	}
}

func TestMultiScope_NativePassThroughTPMEstimationAndCap4096(t *testing.T) {
	ctx := context.Background()
	tenants := tenant.NewStore()
	tenants.Set("org-native", &tenant.OrgConfig{
		RateLimiting: &tenant.RateLimitConfig{
			Enabled:             true,
			GlobalTPM:           5000,
			DefaultOutputTokens: 4096,
		},
	})
	mdb := modeldb.New(modeldb.BundledModels, nil)
	limiter := ratelimitplugin.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	p := ratelimitplugin.New(config.RateLimitConfig{Enabled: true}, nil, limiter)
	t.Cleanup(p.Stop)
	p.SetTenantStore(tenants)
	p.SetModelDB(func() *modeldb.ModelDB { return mdb })

	// Native Anthropic pass-through with max_tokens=6000 exceeds GlobalTPM=5000
	// even though rc.Request is nil (estimated via rc.PassThrough.ChatRequest).
	anthRC := models.AcquireRequestContext()
	t.Cleanup(anthRC.Release)
	anthRC.EndpointType = "anthropic_messages"
	anthRC.Metadata["org_id"] = "org-native"
	anthRC.Metadata["auth_key_id"] = "k1"
	anthRC.Model = "claude-sonnet-4-5"
	anthRC.PassThrough = requestview.Anthropic([]byte(`{"model":"claude-sonnet-4-5","max_tokens":6000,"messages":[{"role":"user","content":"hello"}]}`))
	if res := p.ProcessRequest(ctx, anthRC); res.Error == nil || res.Error.Status != http.StatusTooManyRequests {
		t.Fatalf("native Anthropic max_tokens=6000 under GlobalTPM=5000: got %v, want 429", res.Error)
	}

	// Native OpenAI Responses with max_output_tokens=5500 exceeds GlobalTPM=5000.
	respRC := models.AcquireRequestContext()
	t.Cleanup(respRC.Release)
	respRC.EndpointType = "responses"
	respRC.Metadata["org_id"] = "org-native"
	respRC.Metadata["auth_key_id"] = "k1"
	respRC.Model = "gpt-4o-mini"
	respRC.PassThrough = requestview.Responses([]byte(`{"model":"gpt-4o-mini","max_output_tokens":5500,"input":"hello"}`))
	if res := p.ProcessRequest(ctx, respRC); res.Error == nil || res.Error.Status != http.StatusTooManyRequests {
		t.Fatalf("native Responses max_output_tokens=5500 under GlobalTPM=5000: got %v, want 429", res.Error)
	}

	// Native Gemini /v1beta with no maxOutputTokens uses the org's
	// default_output_tokens=4096 cap for gpt-4o-mini (MaxOutputTokens=16384 ->
	// capped at 4096), fitting under 5000 once, then rejecting a second
	// concurrent call (4096+4096 > 5000).
	gemRC1 := models.AcquireRequestContext()
	t.Cleanup(gemRC1.Release)
	gemRC1.EndpointType = "genai_generate"
	gemRC1.Metadata["org_id"] = "org-native"
	gemRC1.Metadata["auth_key_id"] = "k1"
	gemRC1.Model = "gpt-4o-mini"
	gemRC1.PassThrough = requestview.Gemini([]byte(`{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`), "gpt-4o-mini", false)
	if res := p.ProcessRequest(ctx, gemRC1); res.Error != nil {
		t.Fatalf("native Gemini #1 under GlobalTPM=5000 (cap-4096): refused %v", res.Error)
	}
	gemRC2 := models.AcquireRequestContext()
	t.Cleanup(gemRC2.Release)
	gemRC2.EndpointType = "genai_generate"
	gemRC2.Metadata["org_id"] = "org-native"
	gemRC2.Metadata["auth_key_id"] = "k1"
	gemRC2.Model = "gpt-4o-mini"
	gemRC2.PassThrough = requestview.Gemini([]byte(`{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`), "gpt-4o-mini", false)
	if res := p.ProcessRequest(ctx, gemRC2); res.Error == nil || res.Error.Status != http.StatusTooManyRequests {
		t.Fatalf("native Gemini #2 concurrent under GlobalTPM=5000: got %v, want 429", res.Error)
	}
	// Settle gemRC1 to actual 100 tokens -> frees budget for gemRC3.
	gemRC1.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 40, CompletionTokens: 60, TotalTokens: 100}}
	p.ProcessResponse(ctx, gemRC1)
	if res := p.ProcessRequest(ctx, gemRC2); res.Error != nil {
		t.Fatalf("native Gemini after settlement refused: %v", res.Error)
	}
	p.ProcessResponse(ctx, gemRC2)
}

// A token count (Anthropic count_tokens, Gemini countTokens) uses no tokens: no
// token limit, be it the org's, a key's, a provider's or a key's own
// rate_limit_tpm, holds its prompt, not even a prompt larger than the whole
// limit. It still counts as a request, and is refused once other requests have
// spent the minute's tokens.
func TestMultiScope_TokenCountsUseNoTokens(t *testing.T) {
	ctx := context.Background()
	fits, tooLong := strings.Repeat("word ", 64), strings.Repeat("word ", 640) // about 80 and 800 tokens
	for _, c := range []struct {
		endpoint string
		view     func(text string) requestview.NoChatAnswerView
	}{
		{"anthropic_count_tokens", func(text string) requestview.NoChatAnswerView {
			return requestview.AnthropicCountTokens([]byte(`{"model":"m1","messages":[{"role":"user","content":"` + text + `"}]}`))
		}},
		{"genai_count_tokens", func(text string) requestview.NoChatAnswerView {
			return requestview.GeminiCountTokens([]byte(`{"contents":[{"role":"user","parts":[{"text":"`+text+`"}]}]}`), "m1")
		}},
	} {
		newCount := func(orgID, keyID, text string) *models.RequestContext {
			rc := models.AcquireRequestContext()
			t.Cleanup(rc.Release)
			rc.EndpointType = c.endpoint
			rc.Model = "m1"
			rc.Metadata["org_id"] = orgID
			rc.Metadata["auth_key_id"] = keyID
			rc.PassThrough = c.view(text)
			return rc
		}
		t.Run(c.endpoint+"/org, key and provider limits", func(t *testing.T) {
			tenants := tenant.NewStore()
			if err := tenants.Set("org-count", &tenant.OrgConfig{RateLimiting: &tenant.RateLimitConfig{
				Enabled: true, GlobalRPM: 50, GlobalTPM: 100, PerKeyTPM: 100,
				Providers: map[string]*tenant.RateLimitBucket{"p1": {TPM: 100}},
			}}); err != nil {
				t.Fatal(err)
			}
			lim := ratelimitplugin.NewRateLimiter()
			t.Cleanup(lim.Stop)
			p := ratelimitplugin.New(config.RateLimitConfig{Enabled: true}, nil, lim)
			t.Cleanup(p.Stop)
			p.SetTenantStore(tenants)

			for i, text := range []string{fits, fits, fits, tooLong} {
				rc := newCount("org-count", "k1", text)
				if res := p.ProcessRequest(ctx, rc); res.Error != nil {
					t.Fatalf("count %d refused: %v", i+1, res.Error)
				}
				hold, apiErr := p.AdmitProviderCapacity(ctx, rc, "p1", true)
				if apiErr != nil {
					t.Fatalf("count %d refused by the provider's limit: %v", i+1, apiErr)
				}
				hold.Attach(rc)
				rc.Metadata[models.ResponseStatusMetadataKey] = "200"
				p.ProcessResponse(ctx, rc)
				if got := headerMap(rc)["x-ratelimit-remaining-tokens"]; got != "100" {
					t.Errorf("count %d: x-ratelimit-remaining-tokens = %q, want 100", i+1, got)
				}
			}
			snap, err := p.UsageSnapshot(ctx, "org-count")
			if err != nil {
				t.Fatal(err)
			}
			if org, prov := snap.Org.Usage, snap.Providers["p1"].Usage; org.TPM != 0 || prov.TPM != 0 || org.RPM != 4 {
				t.Errorf("after 4 counts: org TPM=%d, provider TPM=%d, org RPM=%d, want 0, 0 and 4", org.TPM, prov.TPM, org.RPM)
			}

			chat := models.AcquireRequestContext()
			t.Cleanup(chat.Release)
			chat.EndpointType = "chat"
			chat.Model = "m1"
			chat.Metadata["org_id"] = "org-count"
			chat.Metadata["auth_key_id"] = "k1"
			chat.Request = &models.ChatCompletionRequest{Model: "m1", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
			if res := p.ProcessRequest(ctx, chat); res.Error != nil {
				t.Fatalf("chat after the counts refused: %v", res.Error)
			}
			chat.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 40, CompletionTokens: 60, TotalTokens: 100}}
			p.ProcessResponse(ctx, chat)
			if res := p.ProcessRequest(ctx, newCount("org-count", "k1", fits)); res.Error == nil || res.Error.Status != http.StatusTooManyRequests {
				t.Errorf("count with the minute's tokens spent: got %v, want 429", res.Error)
			}
		})
		t.Run(c.endpoint+"/key's own rate_limit_tpm", func(t *testing.T) {
			ks := auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{{
				Name: "count", Key: "sk-count-tokens-test", RateLimitTPM: 100,
			}}})
			key := ks.Authenticate("sk-count-tokens-test")
			lim := ratelimitplugin.NewRateLimiter()
			t.Cleanup(lim.Stop)
			p := ratelimitplugin.New(config.RateLimitConfig{Enabled: true}, ks, lim)
			t.Cleanup(p.Stop)
			for i, text := range []string{fits, fits, tooLong} {
				rc := newCount("", key.ID, text)
				if res := p.ProcessRequest(ctx, rc); res.Error != nil {
					t.Fatalf("count %d refused: %v", i+1, res.Error)
				}
				rc.Metadata[models.ResponseStatusMetadataKey] = "200"
				p.ProcessResponse(ctx, rc)
				if got := rc.Metadata["ratelimit_tokens_remaining"]; got != "100" {
					t.Errorf("count %d: ratelimit_tokens_remaining = %q, want 100", i+1, got)
				}
			}
		})
	}
}

// An org config saved without default_output_tokens reserves no output tokens
// for a request that sets no max_tokens, as token limits did before the field:
// a global_tpm far below 4096 admits such requests side by side instead of
// refusing each one for good. Setting default_output_tokens opts into the
// output reservation.
func TestMultiScope_UnsetDefaultOutputTokensReservesPromptOnly(t *testing.T) {
	ctx := context.Background()
	mdb := modeldb.New(modeldb.BundledModels, nil)
	newPlugin := func(rl *tenant.RateLimitConfig) *ratelimitplugin.Plugin {
		tenants := tenant.NewStore()
		tenants.Set("org-compat", &tenant.OrgConfig{RateLimiting: rl})
		limiter := ratelimitplugin.NewRateLimiter()
		t.Cleanup(limiter.Stop)
		p := ratelimitplugin.New(config.RateLimitConfig{Enabled: true}, nil, limiter)
		t.Cleanup(p.Stop)
		p.SetTenantStore(tenants)
		p.SetModelDB(func() *modeldb.ModelDB { return mdb })
		return p
	}
	// gpt-4o-mini declares 16384 output tokens; the request sets no max_tokens.
	chat := func() *models.RequestContext {
		rc := models.AcquireRequestContext()
		t.Cleanup(rc.Release)
		rc.Metadata["org_id"] = "org-compat"
		rc.Metadata["auth_key_id"] = "k1"
		rc.Model = "gpt-4o-mini"
		rc.Request = &models.ChatCompletionRequest{
			Model:    "gpt-4o-mini",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
		}
		return rc
	}

	// Unset: each request holds its prompt only, so several fit at once.
	p := newPlugin(&tenant.RateLimitConfig{Enabled: true, GlobalTPM: 1000})
	var last *models.RequestContext
	for i := 0; i < 3; i++ {
		last = chat()
		if res := p.ProcessRequest(ctx, last); res.Error != nil {
			t.Fatalf("request %d without max_tokens under global_tpm=1000 (default_output_tokens unset): refused %v", i+1, res.Error)
		}
	}
	rem, err := strconv.Atoi(headerMap(last)["x-ratelimit-remaining-tokens"])
	if err != nil || rem < 900 {
		t.Errorf("x-ratelimit-remaining-tokens after three prompt-only holds = %d (err %v), want >= 900", rem, err)
	}

	// default_output_tokens=500: the estimate is the prompt plus 500, so a
	// second concurrent request no longer fits under 1000.
	p = newPlugin(&tenant.RateLimitConfig{Enabled: true, GlobalTPM: 1000, DefaultOutputTokens: 500})
	if res := p.ProcessRequest(ctx, chat()); res.Error != nil {
		t.Fatalf("first request with default_output_tokens=500: refused %v", res.Error)
	}
	res := p.ProcessRequest(ctx, chat())
	if res.Error == nil || res.Error.Status != http.StatusTooManyRequests {
		t.Fatalf("second concurrent request with default_output_tokens=500: got %v, want 429", res.Error)
	}
	if res.Error.RetryAfter == "" {
		t.Errorf("a request that fits once the first settles must carry Retry-After")
	}

	// default_output_tokens=4096: the estimate alone exceeds 1000, refused
	// for good with no Retry-After.
	p = newPlugin(&tenant.RateLimitConfig{Enabled: true, GlobalTPM: 1000, DefaultOutputTokens: 4096})
	res = p.ProcessRequest(ctx, chat())
	if res.Error == nil || res.Error.Status != http.StatusTooManyRequests {
		t.Fatalf("request with default_output_tokens=4096 under global_tpm=1000: got %v, want 429", res.Error)
	}
	if meta, ok := res.Error.Metadata.(map[string]any); !ok || meta["retryable"] != false {
		t.Errorf("oversized estimate metadata = %#v, want retryable=false", res.Error.Metadata)
	}
}

func TestMultiScope_HotReloadAndAdminUsageEndpoint(t *testing.T) {
	up := startR7Upstream(t)
	cfg := config.DefaultConfig()
	cfg.Admin.Token = "rl-usage-admin-token-0123456789abcdef"
	cfg.Auth.Enabled = true
	cfg.RateLimiting.Enabled = true
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: up.URL + "/v1", APIKey: "node-op-key", APIFormat: "openai", Models: []string{r7Model},
	}
	rawKey := "sk-agentcc-hotreload-0123456789abcdef"
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "hotreload-key", Key: rawKey, Owner: "owner", KeyType: "internal",
		Metadata: map[string]string{"org_id": "org-hot", "team": "platform"},
	}}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	tenants := tenant.NewStore()
	limiter := ratelimitplugin.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	rlPlugin := ratelimitplugin.New(cfg.RateLimiting, keyStore, limiter)
	t.Cleanup(rlPlugin.Stop)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), rlPlugin)
	var mdb atomic.Pointer[modeldb.ModelDB]
	mdb.Store(modeldb.New(modeldb.BundledModels, nil))
	reg := metrics.NewRegistry()
	srv := server.New(cfg, "", registry, engine, keyStore, nil, nil, reg, &mdb, tenants, nil)
	t.Cleanup(func() { srv.Shutdown(context.Background()) })

	adminHandler := srv.AdminHandler()

	// 1. Push org config with global_rpm=1 and teams.platform.rpm=5 via PUT /-/orgs/org-hot/config.
	putConfig := func(globalRPM int) {
		body := fmt.Sprintf(`{"rate_limiting":{"enabled":true,"global_rpm":%d,"teams":{"platform":{"rpm":5}}}}`, globalRPM)
		req := httptest.NewRequest(http.MethodPut, "/-/orgs/org-hot/config", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+cfg.Admin.Token)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		adminHandler.ServeHTTP(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("PUT /-/orgs/org-hot/config: %d %s", w.Code, w.Body.String())
		}
	}
	putConfig(1)

	sendChat := func() *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
			strings.NewReader(`{"model":"`+r7Model+`","max_tokens":50,"messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("Authorization", "Bearer "+rawKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.Handlers().ChatCompletion(w, req)
		return w
	}

	if w := sendChat(); w.Code != http.StatusOK {
		t.Fatalf("chat #1: %d %s", w.Code, w.Body.String())
	}
	if w := sendChat(); w.Code != http.StatusTooManyRequests {
		t.Fatalf("chat #2 under global_rpm=1: %d %s, want 429", w.Code, w.Body.String())
	} else if got := w.Header().Get("x-agentcc-ratelimit-scope"); got != "org" {
		t.Errorf("429 x-agentcc-ratelimit-scope = %q, want org", got)
	}

	// 2. Unauthenticated GET /-/orgs/org-hot/ratelimits/usage returns 401.
	unauthReq := httptest.NewRequest(http.MethodGet, "/-/orgs/org-hot/ratelimits/usage", nil)
	unauthW := httptest.NewRecorder()
	adminHandler.ServeHTTP(unauthW, unauthReq)
	if unauthW.Code != http.StatusUnauthorized {
		t.Fatalf("unauthenticated usage endpoint: %d, want 401", unauthW.Code)
	}

	// 3. Authenticated GET /-/orgs/org-hot/ratelimits/usage returns live counts.
	usageReq := httptest.NewRequest(http.MethodGet, "/-/orgs/org-hot/ratelimits/usage", nil)
	usageReq.Header.Set("Authorization", "Bearer "+cfg.Admin.Token)
	usageW := httptest.NewRecorder()
	adminHandler.ServeHTTP(usageW, usageReq)
	if usageW.Code != http.StatusOK {
		t.Fatalf("GET usage: %d %s", usageW.Code, usageW.Body.String())
	}
	var snap ratelimitplugin.OrgRateLimitUsage
	if err := json.Unmarshal(usageW.Body.Bytes(), &snap); err != nil {
		t.Fatalf("unmarshal usage: %v", err)
	}
	if !snap.Enabled || snap.Org.Limits.RPM != 1 || snap.Org.Usage.RPM != 1 {
		t.Errorf("unexpected org usage snapshot: %+v", snap.Org)
	}
	if team, ok := snap.Teams["platform"]; !ok || team.Limits.RPM != 5 || team.Usage.RPM != 1 {
		t.Errorf("unexpected team usage snapshot: %+v", snap.Teams)
	}

	// 4. Hot-reload via PUT /-/orgs/org-hot/config raising global_rpm=5 takes effect immediately.
	putConfig(5)
	if w := sendChat(); w.Code != http.StatusOK {
		t.Fatalf("chat #3 after hot-reload to global_rpm=5: %d %s, want 200", w.Code, w.Body.String())
	}
}

func TestMultiScope_StreamingDisconnectReleasesConcurrencyLeaseImmediately(t *testing.T) {
	started := make(chan struct{})
	releaseUpstream := make(chan struct{})
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/chat/completions") {
			w.WriteHeader(http.StatusOK)
			_, _ = io.WriteString(w, `{"object":"list","data":[]}`)
			return
		}
		body, _ := io.ReadAll(r.Body)
		if strings.Contains(string(body), `"stream":true`) {
			w.Header().Set("Content-Type", "text/event-stream")
			fl, _ := w.(http.Flusher)
			_, _ = io.WriteString(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\""+r7Model+"\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"hi\"}}]}\n\n")
			if fl != nil {
				fl.Flush()
			}
			select {
			case <-started:
			default:
				close(started)
			}
			select {
			case <-r.Context().Done():
			case <-releaseUpstream:
			}
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"c1","object":"chat.completion","created":1,"model":"`+r7Model+`","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":5,"total_tokens":10}}`)
	}))
	t.Cleanup(func() {
		close(releaseUpstream)
		up.Close()
	})

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.RateLimiting.Enabled = true
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: up.URL + "/v1", APIKey: "k", APIFormat: "openai", Models: []string{r7Model},
	}
	rawKey := "sk-agentcc-stream-conc-0123456789abcdef"
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "stream-key", Key: rawKey, Owner: "o", KeyType: "internal",
		Metadata: map[string]string{"org_id": "org-stream"},
	}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	tenants := tenant.NewStore()
	tenants.Set("org-stream", &tenant.OrgConfig{
		RateLimiting: &tenant.RateLimitConfig{Enabled: true, GlobalMaxConcurrent: 1},
	})
	limiter := ratelimitplugin.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	rlPlugin := ratelimitplugin.New(cfg.RateLimiting, keyStore, limiter)
	t.Cleanup(rlPlugin.Stop)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), rlPlugin)
	var mdb atomic.Pointer[modeldb.ModelDB]
	mdb.Store(modeldb.New(modeldb.BundledModels, nil))
	srv := server.New(cfg, "", registry, engine, keyStore, nil, nil, nil, &mdb, tenants, nil)
	t.Cleanup(func() { srv.Shutdown(context.Background()) })

	streamCtx, cancelStream := context.WithCancel(context.Background())
	streamDone := make(chan struct{})
	go func() {
		defer close(streamDone)
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
			bytes.NewBufferString(`{"model":"`+r7Model+`","stream":true,"messages":[{"role":"user","content":"hold"}]}`)).WithContext(streamCtx)
		req.Header.Set("Authorization", "Bearer "+rawKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.Handlers().ChatCompletion(w, req)
	}()

	select {
	case <-started:
	case <-time.After(3 * time.Second):
		t.Fatal("stream did not start in time")
	}

	// While stream holds the 1 concurrency slot, a second request gets 429.
	req2 := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		bytes.NewBufferString(`{"model":"`+r7Model+`","messages":[{"role":"user","content":"blocked"}]}`))
	req2.Header.Set("Authorization", "Bearer "+rawKey)
	req2.Header.Set("Content-Type", "application/json")
	w2 := httptest.NewRecorder()
	srv.Handlers().ChatCompletion(w2, req2)
	if w2.Code != http.StatusTooManyRequests {
		t.Fatalf("concurrent request while stream in flight: %d %s, want 429", w2.Code, w2.Body.String())
	}
	if got := w2.Header().Get("x-agentcc-ratelimit-scope"); got != "org" {
		t.Errorf("429 scope header = %q, want org", got)
	}

	// Cancel client stream mid-flight -> lease must release immediately.
	cancelStream()
	select {
	case <-streamDone:
	case <-time.After(3 * time.Second):
		t.Fatal("stream handler did not exit after client disconnect")
	}

	req3 := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		bytes.NewBufferString(`{"model":"`+r7Model+`","messages":[{"role":"user","content":"after disconnect"}]}`))
	req3.Header.Set("Authorization", "Bearer "+rawKey)
	req3.Header.Set("Content-Type", "application/json")
	w3 := httptest.NewRecorder()
	srv.Handlers().ChatCompletion(w3, req3)
	if w3.Code != http.StatusOK {
		t.Fatalf("request after stream disconnect: %d %s, want 200 (lease leaked!)", w3.Code, w3.Body.String())
	}
}

// With default_output_tokens the replicas count a key's own tokens together. (Without it
// each counts for itself: TestAKeysOwnTokensAreCountedByEachReplica.)
func TestRedis_ConfigKeyTPMSharedAcrossReplicasAndEmitsHeaders(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("set TEST_REDIS_ADDR to run Redis-backed multi-replica key TPM test")
	}
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	prefix := fmt.Sprintf("test:PR2KeyTPM:%d:", time.Now().UnixNano())

	newReplica := func() (*ratelimitplugin.Plugin, string, *redisstate.Client) {
		c, err := redisstate.NewClient(redisstate.Config{Address: addr, DB: db, Timeout: 2 * time.Second})
		if err != nil {
			t.Fatalf("redis connect: %v", err)
		}
		t.Cleanup(func() { _ = c.Close() })
		local := ratelimitplugin.NewRateLimiter()
		t.Cleanup(local.Stop)
		ks := auth.NewKeyStore(config.AuthConfig{
			Enabled: true,
			Keys:    []config.AuthKeyConfig{{Name: "k-shared", Key: "sk-shared-key-tpm", RateLimitTPM: 1000}},
		})
		key := ks.Authenticate("sk-shared-key-tpm")
		p := ratelimitplugin.New(config.RateLimitConfig{Enabled: true}, ks, redisstate.NewRateLimiter(c, local, prefix))
		t.Cleanup(p.Stop)
		p.SetTenantStore(byEstimateOrg(t, "org-shared"))
		return p, key.ID, c
	}

	repA, keyID, c := newReplica()
	repB, _, _ := newReplica()
	t.Cleanup(func() {
		ctx := context.Background()
		iter := c.Redis().Scan(ctx, 0, prefix+"*", 200).Iterator()
		for iter.Next(ctx) {
			c.Redis().Del(ctx, iter.Val())
		}
	})

	ctx := context.Background()
	rc1 := models.AcquireRequestContext()
	defer rc1.Release()
	rc1.Metadata["auth_key_id"], rc1.Metadata["org_id"] = keyID, "org-shared"
	mt := 400
	rc1.Request = &models.ChatCompletionRequest{
		Model:     "gpt-4o",
		MaxTokens: &mt,
		Messages:  []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	}
	if res := repA.ProcessRequest(ctx, rc1); res.Error != nil {
		t.Fatalf("replica A #1 refused: %v", res.Error)
	}
	rc1.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 500, CompletionTokens: 600, TotalTokens: 1100}}
	repA.ProcessResponse(ctx, rc1)

	hdrs := headerMap(rc1)
	if hdrs["x-ratelimit-limit-tokens"] != "1000" || hdrs["x-ratelimit-remaining-tokens"] != "0" {
		t.Errorf("replica A token headers = limit:%q rem:%q, want 1000/0", hdrs["x-ratelimit-limit-tokens"], hdrs["x-ratelimit-remaining-tokens"])
	}

	// Replica B sees the 1100 tokens spent by Replica A in Redis and refuses.
	rc2 := models.AcquireRequestContext()
	defer rc2.Release()
	rc2.Metadata["auth_key_id"], rc2.Metadata["org_id"] = keyID, "org-shared"
	rc2.Request = &models.ChatCompletionRequest{
		Model:     "gpt-4o",
		MaxTokens: &mt,
		Messages:  []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	}
	res := repB.ProcessRequest(ctx, rc2)
	if res.Error == nil || res.Error.Status != http.StatusTooManyRequests || res.Error.Code != "token_rate_limit_exceeded" {
		t.Fatalf("replica B #2: got %+v, want 429 token_rate_limit_exceeded", res.Error)
	}
	if got := res.Error.Headers["x-agentcc-ratelimit-scope"]; got != "key:"+keyID {
		t.Errorf("replica B scope header = %q, want key:%s", got, keyID)
	}
}

// Regression test: model-scope 429 error metadata never
// echoes a model ID or routed ARN in the JSON body while x-agentcc-ratelimit-scope
// masks rc.RoutedModel back to rc.Model.
func TestMultiScope_ModelScopeRefusalMasksRoutedModelAndKeepsMetadataSafe(t *testing.T) {
	ctx := context.Background()
	tenants := tenant.NewStore()
	if err := tenants.Set("org-m", &tenant.OrgConfig{
		RateLimiting: &tenant.RateLimitConfig{
			Enabled:     true,
			PerModelRPM: 1,
		},
	}); err != nil {
		t.Fatal(err)
	}
	lim := ratelimitplugin.NewRateLimiter()
	t.Cleanup(lim.Stop)
	p := ratelimitplugin.New(config.RateLimitConfig{Enabled: true}, nil, lim)
	t.Cleanup(p.Stop)
	p.SetTenantStore(tenants)

	const secretARN = "bedrock/arn:aws:bedrock:eu-west-1:000000000000:inference-profile/eu.secret"
	mk := func(reqModel, routed string) *models.RequestContext {
		rc := models.AcquireRequestContext()
		t.Cleanup(rc.Release)
		rc.Model = reqModel
		rc.RoutedModel = routed
		rc.Metadata["org_id"] = "org-m"
		rc.Metadata["auth_key_id"] = "k1"
		rc.Request = &models.ChatCompletionRequest{
			Model:    reqModel,
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		}
		return rc
	}

	if res := p.ProcessRequest(ctx, mk(secretARN, "")); res.Error != nil {
		t.Fatalf("req #1 refused: %v", res.Error)
	}
	res := p.ProcessRequest(ctx, mk("old-alias", secretARN))
	if res.Error == nil || res.Error.Status != http.StatusTooManyRequests {
		t.Fatalf("req #2 = %+v, want 429", res.Error)
	}
	if got := res.Error.Headers["x-agentcc-ratelimit-scope"]; got != "model:old-alias" {
		t.Errorf("x-agentcc-ratelimit-scope = %q, want model:old-alias", got)
	}
	meta, _ := res.Error.Metadata.(map[string]any)
	if got, _ := meta["scope"].(string); got != "model" {
		t.Errorf("error.metadata.scope = %q, want %q (must never echo model ID/ARN in JSON body)", got, "model")
	}
	raw, _ := json.Marshal(res.Error)
	if strings.Contains(string(raw), secretARN) {
		t.Errorf("serialized 429 leaked routed target ARN: %s", raw)
	}
}

// Regression test for Item 7: key-scope RPS and concurrency write to the exact
// same counterKeyID (e.g. key name alias) that RPM, TPM, and UsageSnapshot read.
func TestMultiScope_KeyScopeAliasConsistentAcrossAllFourDimensionsAndUsage(t *testing.T) {
	ctx := context.Background()
	tenants := tenant.NewStore()
	if err := tenants.Set("org-alias", &tenant.OrgConfig{
		RateLimiting: &tenant.RateLimitConfig{
			Enabled: true,
			Keys: map[string]*tenant.RateLimitBucket{
				"prod-key-name": {RPM: 10, TPM: 5000, RPS: 5, MaxConcurrent: 2},
			},
		},
	}); err != nil {
		t.Fatal(err)
	}
	lim := ratelimitplugin.NewRateLimiter()
	t.Cleanup(lim.Stop)
	p := ratelimitplugin.New(config.RateLimitConfig{Enabled: true}, nil, lim)
	t.Cleanup(p.Stop)
	p.SetTenantStore(tenants)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "gpt-4o"
	rc.Metadata["org_id"] = "org-alias"
	rc.Metadata["auth_key_id"] = "kid_internal_42"
	rc.Metadata["auth_key_name"] = "prod-key-name"
	mt := 100
	rc.Request = &models.ChatCompletionRequest{
		Model:     "gpt-4o",
		MaxTokens: &mt,
		Messages:  []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	}

	if res := p.ProcessRequest(ctx, rc); res.Error != nil {
		t.Fatalf("ProcessRequest refused: %v", res.Error)
	}
	snap, err := p.UsageSnapshot(ctx, "org-alias")
	if err != nil {
		t.Fatalf("UsageSnapshot: %v", err)
	}
	ku, ok := snap.Keys["prod-key-name"]
	if !ok {
		t.Fatalf("UsageSnapshot missing key prod-key-name: %+v", snap.Keys)
	}
	if ku.Usage.RPM != 1 || ku.Usage.RPS != 1 || ku.Usage.ActiveConcurrent != 1 || ku.Usage.TPM <= 0 {
		t.Errorf("UsageSnapshot[prod-key-name] = %+v, want RPM=1 RPS=1 ActiveConcurrent=1 TPM>0", ku.Usage)
	}
	p.ProcessResponse(ctx, rc)
}

type captureKeysLimiter struct {
	*ratelimitplugin.RateLimiter
	mu   sync.Mutex
	keys []string
}

func (c *captureKeysLimiter) AllowN(checks []redisstate.LimitCheck) redisstate.LimitDecision {
	c.mu.Lock()
	for _, ch := range checks {
		c.keys = append(c.keys, ch.Key)
	}
	c.mu.Unlock()
	return c.RateLimiter.AllowN(checks)
}

// byEstimateOrg is a store with an organization that has no limits, and has chosen that a
// call fits under a token limit before it goes out.
func byEstimateOrg(t *testing.T, id string) *tenant.Store {
	t.Helper()
	tenants := tenant.NewStore()
	if err := tenants.Set(id, &tenant.OrgConfig{RateLimiting: &tenant.RateLimitConfig{Enabled: true, DefaultOutputTokens: 500}}); err != nil {
		t.Fatal(err)
	}
	return tenants
}

// Regression test for Item 8: config-file keys with both RPM and TPM, of an organization
// without limits, must share one Redis Cluster hash tag to avoid CROSSSLOT.
func TestMultiScope_StandaloneKeyTPMUsesSameRedisClusterHashTag(t *testing.T) {
	base := ratelimitplugin.NewRateLimiter()
	t.Cleanup(base.Stop)
	spy := &captureKeysLimiter{RateLimiter: base}
	ks := auth.NewKeyStore(config.AuthConfig{
		Enabled: true,
		Keys: []config.AuthKeyConfig{{
			Name: "standalone", Key: "sk-standalone-tag-test",
			RateLimitRPM: 10, RateLimitTPM: 1000,
		}},
	})
	key := ks.Authenticate("sk-standalone-tag-test")
	p := ratelimitplugin.New(config.RateLimitConfig{Enabled: true}, ks, spy)
	t.Cleanup(p.Stop)
	p.SetTenantStore(byEstimateOrg(t, "org-tag"))

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata["auth_key_id"], rc.Metadata["org_id"] = key.ID, "org-tag"
	mt := 50
	rc.Request = &models.ChatCompletionRequest{
		Model:     "gpt-4o",
		MaxTokens: &mt,
		Messages:  []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	}
	if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatalf("ProcessRequest refused: %v", res.Error)
	}
	p.ProcessResponse(context.Background(), rc)

	if len(spy.keys) != 2 {
		t.Fatalf("captured keys = %v, want 2 (rpm + tpm)", spy.keys)
	}
	tagOf := func(k string) string {
		s := strings.IndexByte(k, '{')
		e := strings.IndexByte(k, '}')
		if s < 0 || e <= s {
			return ""
		}
		return k[s : e+1]
	}
	t0, t1 := tagOf(spy.keys[0]), tagOf(spy.keys[1])
	if t0 == "" || t0 != t1 {
		t.Fatalf("standalone key hash tags differ (%q vs %q) for keys %v — would CROSSSLOT in Redis Cluster", t0, t1, spy.keys)
	}
}

// Regression test for Items 9a & 9b plus P2 guards:
// - TPM is refunded when ProcessResponse runs with empty rc.Errors on timeout/cancel/nil-response;
// - non-response pass-throughs (genai_embed) keep estimate unless upstream_status >= 400;
// - concurrency lease keepalive survives cancellation of a short-lived dial/open context;
// - AdmitProviderCapacity(ctx, nil, "p1") is nil-safe and video endpoints reserve 0 output tokens.
func TestMultiScope_RefundOnEmptyErrorsAndKeepaliveSurvivesShortContext(t *testing.T) {
	tenants := tenant.NewStore()
	if err := tenants.Set("org-life", &tenant.OrgConfig{
		RateLimiting: &tenant.RateLimitConfig{
			Enabled:             true,
			GlobalTPM:           100,
			GlobalMaxConcurrent: 1,
		},
	}); err != nil {
		t.Fatal(err)
	}
	lim := ratelimitplugin.NewRateLimiter()
	t.Cleanup(lim.Stop)
	p := ratelimitplugin.New(config.RateLimitConfig{Enabled: true}, nil, lim)
	t.Cleanup(p.Stop)
	p.SetTenantStore(tenants)

	// P2 nil rc guard must not panic.
	if hold, apiErr := p.AdmitProviderCapacity(context.Background(), nil, "p1", false); hold != nil || apiErr != nil {
		t.Fatalf("AdmitProviderCapacity(nil rc) = (%v, %v), want (nil, nil)", hold, apiErr)
	}

	// 9a: Timeout / nil-response with empty rc.Errors must refund full TPM estimate.
	openCtx, cancelOpen := context.WithCancel(context.Background())
	rc1 := models.AcquireRequestContext()
	defer rc1.Release()
	rc1.EndpointType = "chat"
	rc1.Model = "gpt-4o"
	rc1.Metadata["org_id"] = "org-life"
	rc1.Metadata["auth_key_id"] = "k1"
	mt := 90
	rc1.Request = &models.ChatCompletionRequest{
		Model:     "gpt-4o",
		MaxTokens: &mt,
		Messages:  []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	}
	if res := p.ProcessRequest(openCtx, rc1); res.Error != nil {
		t.Fatalf("rc1 ProcessRequest refused: %v", res.Error)
	}
	// 9b: Cancelling the short-lived open context must NOT drop the active lease before ProcessResponse.
	cancelOpen()
	time.Sleep(15 * time.Millisecond)
	rcConcurrent := models.AcquireRequestContext()
	defer rcConcurrent.Release()
	rcConcurrent.Model = "gpt-4o"
	rcConcurrent.Metadata["org_id"] = "org-life"
	rcConcurrent.Metadata["auth_key_id"] = "k1"
	rcConcurrent.Request = &models.ChatCompletionRequest{Model: "gpt-4o", MaxTokens: &mt, Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
	if res := p.ProcessRequest(context.Background(), rcConcurrent); res.Error == nil || res.Error.Status != http.StatusTooManyRequests {
		t.Fatalf("concurrent request while stream open got %+v, want 429 concurrency refusal", res.Error)
	}

	// Simulate timeout / stream-open error where rc.Errors is empty and rc.Response == nil.
	rc1.Flags.Timeout = true
	p.ProcessResponse(context.Background(), rc1)

	snap, err := p.UsageSnapshot(context.Background(), "org-life")
	if err != nil {
		t.Fatalf("UsageSnapshot: %v", err)
	}
	if snap.Org.Usage.TPM != 0 || snap.Org.Usage.ActiveConcurrent != 0 {
		t.Errorf("after timeout with empty rc.Errors: TPM=%d ActiveConcurrent=%d, want 0 and 0",
			snap.Org.Usage.TPM, snap.Org.Usage.ActiveConcurrent)
	}

	// Second request (90 tokens) MUST succeed because rc1's 90-token hold was refunded.
	rc2 := models.AcquireRequestContext()
	defer rc2.Release()
	rc2.EndpointType = "genai_embed"
	rc2.Model = "text-embedding-004"
	rc2.Metadata["org_id"] = "org-life"
	rc2.Metadata["auth_key_id"] = "k1"
	rc2.Metadata[models.ResponseStatusMetadataKey] = "500"
	rc2.Request = &models.ChatCompletionRequest{Model: "text-embedding-004", MaxTokens: &mt, Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"embed this text"`)}}}
	if res := p.ProcessRequest(context.Background(), rc2); res.Error != nil {
		t.Fatalf("rc2 refused (rc1 estimate leaked!): %v", res.Error)
	}
	p.ProcessResponse(context.Background(), rc2)
	snap2, _ := p.UsageSnapshot(context.Background(), "org-life")
	if snap2.Org.Usage.TPM != 0 {
		t.Errorf("genai_embed with upstream_status=500 kept TPM=%d, want 0", snap2.Org.Usage.TPM)
	}
}

func headerMap(rc *models.RequestContext) map[string]string {
	out := make(map[string]string)
	for _, h := range rc.ResponseHeaders() {
		out[strings.ToLower(h.Name)] = h.Value
	}
	return out
}
