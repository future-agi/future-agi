package ratelimit_test

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"strconv"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// usageLimiters are the limiters a gateway can run on. Redis needs TEST_REDIS_ADDR.
var usageLimiters = map[string]func(*testing.T) ratelimitplugin.Limiter{
	"memory": func(*testing.T) ratelimitplugin.Limiter { return ratelimitplugin.NewRateLimiter() },
	"redis": func(t *testing.T) ratelimitplugin.Limiter {
		addr := os.Getenv("TEST_REDIS_ADDR")
		if addr == "" {
			t.Skip("TEST_REDIS_ADDR required")
		}
		db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
		client, err := redisstate.NewClient(redisstate.Config{Address: addr, DB: db, Timeout: 2 * time.Second})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = client.Close() })
		// Redis windows are clock minutes: a test must not start at the end of one.
		if left := time.Until(time.Now().Truncate(time.Minute).Add(time.Minute)); left < 4*time.Second {
			time.Sleep(left + 50*time.Millisecond)
		}
		return redisstate.NewRateLimiter(client, ratelimitplugin.NewRateLimiter(), fmt.Sprintf("test:key-usage:%d:", time.Now().UnixNano()))
	},
}

// The live usage of a key is what enforcement has counted for it, wherever the settings
// of its organization make enforcement count it, and it resets when a refused caller is
// told to come back.
func TestUsageOfAKeyIsWhatEnforcementCounts(t *testing.T) {
	const org = "org-usage"
	for name, tc := range map[string]struct {
		rl       *tenant.RateLimitConfig
		noOrg    bool
		nodeRPM  int
		rpm, tpm int // the key's own
		want     tenant.RateLimitBucket
		enabled  bool
	}{
		"no section":                        {rpm: 2, tpm: 1000, want: tenant.RateLimitBucket{RPM: 2, TPM: 1000}},
		"no section, out of tokens":         {rpm: 9, tpm: 50, want: tenant.RateLimitBucket{RPM: 9, TPM: 50}},
		"section switched off":              {rl: &tenant.RateLimitConfig{GlobalRPM: 1, PerKeyRPM: 1}, rpm: 2, tpm: 1000, want: tenant.RateLimitBucket{RPM: 2, TPM: 1000}},
		"no organization":                   {noOrg: true, rpm: 2, tpm: 1000, want: tenant.RateLimitBucket{RPM: 2, TPM: 1000}},
		"the node's limit":                  {nodeRPM: 2, want: tenant.RateLimitBucket{RPM: 2}},
		"section without limits":            {rl: &tenant.RateLimitConfig{Enabled: true, DefaultOutputTokens: 5}, rpm: 2, tpm: 1000, enabled: true, want: tenant.RateLimitBucket{RPM: 2, TPM: 1000}},
		"section without limits, no tokens": {rl: &tenant.RateLimitConfig{Enabled: true, DefaultOutputTokens: 5}, rpm: 9, tpm: 50, enabled: true, want: tenant.RateLimitBucket{RPM: 9, TPM: 50}},
		"organization's total":              {rl: &tenant.RateLimitConfig{Enabled: true, GlobalRPM: 100, GlobalTPM: 9000}, rpm: 2, tpm: 1000, enabled: true, want: tenant.RateLimitBucket{RPM: 2, TPM: 1000}},
		"organization's for each key":       {rl: &tenant.RateLimitConfig{Enabled: true, PerKeyRPM: 2, PerKeyTPM: 700}, enabled: true, want: tenant.RateLimitBucket{RPM: 2, TPM: 700}},
		"organization's tighter tokens":     {rl: &tenant.RateLimitConfig{Enabled: true, PerKeyTPM: 50}, rpm: 9, tpm: 1000, enabled: true, want: tenant.RateLimitBucket{RPM: 9, TPM: 50}},
		"the key listed by name":            {rl: &tenant.RateLimitConfig{Enabled: true, Keys: map[string]*tenant.RateLimitBucket{"app": {TPM: 700, RPS: 50, MaxConcurrent: 5}}}, rpm: 2, enabled: true, want: tenant.RateLimitBucket{RPM: 2, TPM: 700, RPS: 50, MaxConcurrent: 5}},
	} {
		for backend, limiter := range usageLimiters {
			t.Run(name+"/"+backend, func(t *testing.T) {
				t.Parallel()
				ctx := context.Background()
				keys := auth.NewKeyStore(config.AuthConfig{Enabled: true})
				key, _ := keys.Create("app", "owner", nil, nil, map[string]string{"org_id": org})
				key.RateLimitRPM, key.RateLimitTPM = tc.rpm, tc.tpm
				tenants := tenant.NewStore()
				if err := tenants.Set(org, &tenant.OrgConfig{RateLimiting: tc.rl}); err != nil {
					t.Fatal(err)
				}
				orgID := org
				if tc.noOrg {
					orgID = ""
				}
				l := limiter(t)
				t.Cleanup(l.Stop)
				p := ratelimitplugin.New(config.RateLimitConfig{Enabled: true, GlobalRPM: tc.nodeRPM}, keys, l)
				t.Cleanup(p.Stop)
				p.SetTenantStore(tenants)

				call := func() *models.APIError {
					rc := models.AcquireRequestContext()
					defer rc.Release()
					most := 5
					rc.Model, rc.EndpointType = "gpt-4o", "chat"
					rc.Metadata["auth_key_id"], rc.Metadata["auth_key_name"] = key.ID, key.Name
					if orgID != "" {
						rc.Metadata["org_id"] = orgID
					}
					rc.Request = &models.ChatCompletionRequest{Model: "gpt-4o", MaxTokens: &most, Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
					if res := p.ProcessRequest(ctx, rc); res.Error != nil {
						return res.Error
					}
					rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 10, CompletionTokens: 20, TotalTokens: 30}}
					p.ProcessResponse(ctx, rc)
					return nil
				}
				usage := func() ratelimitplugin.BucketUsage {
					snap, err := p.UsageSnapshot(ctx, orgID, keys.Snapshot(key))
					if err != nil {
						t.Fatal(err)
					}
					if snap.Enabled != tc.enabled {
						t.Fatalf("enabled = %v, want %v", snap.Enabled, tc.enabled)
					}
					return snap.Keys[key.ID]
				}

				if got := usage(); got.Limits != tc.want || got.Usage.RPM != 0 || got.Usage.TPM != 0 {
					t.Fatalf("before any call: %+v, want limits %+v and no usage", got, tc.want)
				}
				for i := range 2 {
					if err := call(); err != nil {
						t.Fatalf("call %d: %v", i+1, err)
					}
				}
				wantTPM := int64(0)
				if tc.want.TPM > 0 {
					wantTPM = 60
				}
				for range 3 { // reading counts nothing
					if got := usage(); got.Usage.RPM != 2 || got.Usage.TPM != wantTPM || got.Usage.ActiveConcurrent != 0 {
						t.Fatalf("after 2 calls of 30 tokens: %+v, want 2 requests and %d tokens", got.Usage, wantTPM)
					}
				}
				refused := call()
				if refused == nil {
					t.Fatal("the third call was served")
				}
				got := usage().Usage
				reset := got.RPMResetAt
				if tc.want.TPM == 50 {
					reset = got.TPMResetAt
				}
				told := time.Now().Add(time.Duration(refused.RetryAfterSec) * time.Second)
				if off := reset.Sub(told).Abs(); off > 1500*time.Millisecond {
					t.Errorf("resets at %s, but the refusal said to retry after %d s (%s)", reset, refused.RetryAfterSec, told)
				}
			})
		}
	}
}

// An organization's own counts reset when its refusals say too, and without a key named
// the snapshot has the configured entries only.
func TestUsageOfAnOrganizationResetsWhenEnforcementDoes(t *testing.T) {
	for backend, limiter := range usageLimiters {
		t.Run(backend, func(t *testing.T) {
			t.Parallel()
			ctx := context.Background()
			tenants := tenant.NewStore()
			if err := tenants.Set("org-total", &tenant.OrgConfig{RateLimiting: &tenant.RateLimitConfig{Enabled: true, GlobalRPM: 1}}); err != nil {
				t.Fatal(err)
			}
			l := limiter(t)
			t.Cleanup(l.Stop)
			p := ratelimitplugin.New(config.RateLimitConfig{Enabled: true}, nil, l)
			t.Cleanup(p.Stop)
			p.SetTenantStore(tenants)
			call := func() *models.APIError {
				rc := models.AcquireRequestContext()
				defer rc.Release()
				rc.Model, rc.EndpointType, rc.Metadata["org_id"], rc.Metadata["auth_key_id"] = "gpt-4o", "chat", "org-total", "k"
				return p.ProcessRequest(ctx, rc).Error
			}
			if err := call(); err != nil {
				t.Fatal(err)
			}
			refused := call()
			if refused == nil {
				t.Fatal("the second call was served")
			}
			snap, err := p.UsageSnapshot(ctx, "org-total")
			if err != nil || snap.Org.Usage.RPM != 1 || len(snap.Keys) != 0 {
				t.Fatalf("snapshot = %+v, %v; want 1 request of the organization and no key", snap, err)
			}
			told := time.Now().Add(time.Duration(refused.RetryAfterSec) * time.Second)
			if off := snap.Org.Usage.RPMResetAt.Sub(told).Abs(); off > 1500*time.Millisecond {
				t.Errorf("resets at %s, but the refusal said %s", snap.Org.Usage.RPMResetAt, told)
			}
		})
	}
}
