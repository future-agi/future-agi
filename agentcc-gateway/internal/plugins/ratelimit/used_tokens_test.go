package ratelimit_test

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// tokenLimits is a gateway with one limit of tokens per minute, and the calls of one key.
type tokenLimits struct {
	t      *testing.T
	plugin *ratelimitplugin.Plugin
	key    *auth.APIKey
}

func newTokenLimits(t *testing.T, rl tenant.RateLimitConfig, keyTPM int) tokenLimits {
	t.Helper()
	return tokenLimitsOf(t, rl, config.AuthKeyConfig{RateLimitTPM: keyTPM}, 0)
}

// tokenLimitsOf is newTokenLimits for a key with other limits of its own, on a node with a
// limit for each key.
func tokenLimitsOf(t *testing.T, rl tenant.RateLimitConfig, key config.AuthKeyConfig, nodeRPM int) tokenLimits {
	t.Helper()
	limiter := ratelimitplugin.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	return tokenLimitsOn(t, limiter, rl, key, nodeRPM)
}

func tokenLimitsOn(t *testing.T, limiter ratelimitplugin.Limiter, rl tenant.RateLimitConfig, key config.AuthKeyConfig, nodeRPM int) tokenLimits {
	t.Helper()
	rl.Enabled = true
	tenants := tenant.NewStore()
	if err := tenants.Set("org-t", &tenant.OrgConfig{RateLimiting: &rl}); err != nil {
		t.Fatal(err)
	}
	key.Name, key.Key = "k", "sk-token-limits"
	keys := auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{key}})
	p := ratelimitplugin.New(config.RateLimitConfig{Enabled: true, GlobalRPM: nodeRPM}, keys, limiter)
	t.Cleanup(p.Stop)
	p.SetTenantStore(tenants)
	return tokenLimits{t, p, keys.Authenticate(key.Key)}
}

func (l tokenLimits) call(prompt string, maxTokens int) *models.RequestContext {
	rc := models.AcquireRequestContext()
	l.t.Cleanup(rc.Release)
	rc.EndpointType, rc.Model, rc.UserID, rc.Provider = "chat", "gpt-4o", "u1", "openai"
	rc.Metadata["org_id"], rc.Metadata["key_team"], rc.Metadata["auth_key_id"] = "org-t", "team-1", l.key.ID
	content, _ := json.Marshal(prompt)
	rc.Request = &models.ChatCompletionRequest{Model: rc.Model, Messages: []models.Message{{Role: "user", Content: content}}}
	if maxTokens > 0 {
		rc.Request.MaxTokens = &maxTokens
	}
	return rc
}

// begins takes the limits of a call as the gateway does: those of the request, and then
// those of the provider that it goes to.
func (l tokenLimits) begins(rc *models.RequestContext) *models.APIError {
	if res := l.plugin.ProcessRequest(l.t.Context(), rc); res.Error != nil {
		return res.Error
	}
	hold, refused := l.plugin.AdmitProviderCapacity(l.t.Context(), rc, rc.Provider, true)
	hold.Attach(rc)
	return refused
}

func (l tokenLimits) ends(rc *models.RequestContext, used int) {
	rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{TotalTokens: used}}
	l.plugin.ProcessResponse(context.Background(), rc)
}

// A limit of tokens per minute acts on what was used, as it did in v1.68: no call is refused
// for its size alone, whatever limit it is. With default_output_tokens the organization has
// chosen that each call fits first.
func TestATokenLimitActsOnWhatWasUsed(t *testing.T) {
	of := &tenant.RateLimitBucket{TPM: 1000}
	for name, tc := range map[string]struct {
		limits tenant.RateLimitConfig
		keyTPM int
		field  string
	}{
		"organization":         {tenant.RateLimitConfig{GlobalTPM: 1000}, 0, "global_tpm"},
		"each key":             {tenant.RateLimitConfig{PerKeyTPM: 1000}, 0, "per_key_tpm"},
		"the key's own":        {tenant.RateLimitConfig{}, 1000, "rate_limit_tpm"},
		"its own beside a RPM": {tenant.RateLimitConfig{GlobalRPM: 100}, 1000, "rate_limit_tpm"},
		"team":                 {tenant.RateLimitConfig{Defaults: &tenant.RateLimitDefaults{Team: of}}, 0, "team_tpm"},
		"user":                 {tenant.RateLimitConfig{Defaults: &tenant.RateLimitDefaults{User: of}}, 0, "user_tpm"},
		"model":                {tenant.RateLimitConfig{Defaults: &tenant.RateLimitDefaults{Model: of}}, 0, "model_tpm"},
		"provider":             {tenant.RateLimitConfig{Defaults: &tenant.RateLimitDefaults{Provider: of}}, 0, "provider_tpm"},
	} {
		long := strings.Repeat("word ", 5000)
		for _, call := range []struct {
			prompt string
			most   int
		}{{"hello", 32000}, {long, 0}, {long, 32000}} {
			t.Run(fmt.Sprintf("%s, %d bytes, max_tokens %d", name, len(call.prompt), call.most), func(t *testing.T) {
				l := newTokenLimits(t, tc.limits, tc.keyTPM)
				for i := range 4 {
					rc := l.call(call.prompt, call.most)
					if refused := l.begins(rc); refused != nil {
						t.Fatalf("call %d, after %d of 1000 tokens: %v", i, 300*i, refused)
					}
					l.ends(rc, 300)
				}
				refused := l.begins(l.call("hello", 0)) // 1200 are used
				if refused == nil || refused.Status != 429 || *refused.Param != tc.field || refused.RetryAfterSec < 1 || refused.RetryAfterSec > 60 {
					t.Fatalf("after 1200 of 1000 tokens: %+v, want a 429 of %s that says when", refused, tc.field)
				}

				chosen := tc.limits
				chosen.DefaultOutputTokens = 100
				l = newTokenLimits(t, chosen, tc.keyTPM)
				refused = l.begins(l.call(call.prompt, call.most))
				if refused == nil || refused.RetryAfter != "" || !strings.Contains(refused.Message, "exceed the configured TPM limit") {
					t.Errorf("with default_output_tokens: %+v, want a refusal for its size", refused)
				}
			})
		}
	}
}

// Many calls at once pass a limit by no more than in v1.68: what each asks for at most is
// held against the organization's limits while it runs. A key's own limit is read only, and
// so is each limit by a call that goes to the provider as it came.
func TestManyCallsAtOnceUnderATokenLimit(t *testing.T) {
	native := func(rc *models.RequestContext) {
		rc.Request, rc.EndpointType = nil, "anthropic_messages"
	}
	for name, tc := range map[string]struct {
		limits tenant.RateLimitConfig
		keyTPM int
		change func(*models.RequestContext)
		run    int
	}{
		"organization":          {tenant.RateLimitConfig{GlobalTPM: 30000}, 0, nil, 4}, // 8,000 each: the fourth finds 24,000
		"each key":              {tenant.RateLimitConfig{PerKeyTPM: 30000}, 0, nil, 4},
		"the key's own":         {tenant.RateLimitConfig{}, 30000, nil, 50},
		"as it came":            {tenant.RateLimitConfig{GlobalTPM: 30000}, 0, native, 50},
		"by estimate, chosen":   {tenant.RateLimitConfig{GlobalTPM: 30000, DefaultOutputTokens: 100}, 0, nil, 3},
		"the key's own, too":    {tenant.RateLimitConfig{DefaultOutputTokens: 100}, 30000, nil, 3},
		"both, the lower holds": {tenant.RateLimitConfig{PerKeyTPM: 30000}, 90000, nil, 4},
	} {
		t.Run(name, func(t *testing.T) {
			l := newTokenLimits(t, tc.limits, tc.keyTPM)
			var running []*models.RequestContext
			for range 50 {
				rc := l.call("hello", 8000)
				if tc.change != nil {
					tc.change(rc)
				}
				if l.begins(rc) == nil {
					running = append(running, rc)
				}
			}
			if len(running) != tc.run {
				t.Fatalf("%d of 50 calls run at once, want %d", len(running), tc.run)
			}
			for _, rc := range running {
				l.ends(rc, 20)
			}
			if refused := l.begins(l.call("hello", 8000)); refused != nil {
				t.Errorf("after they used %d tokens: %v", 20*len(running), refused)
			}
		})
	}
}

// A running call holds one token for four characters of its prompt, whatever the text is, as
// it did in v1.68. Where the organization chose that a call has to fit first, the text that
// takes more tokens than English does counts higher.
func TestTheHoldOfARunningCallIsTheSameForEveryText(t *testing.T) {
	for name, piece := range map[string]string{
		"prose":   "word ",
		"numbers": `{"id":12345,"value":67.891},`,
		"base64":  "aGVsbG8gd29ybGQ5MTIzNDU2Nzg5",
		"chinese": "你好世界",
	} {
		t.Run(name, func(t *testing.T) {
			prompt := strings.Repeat(piece, 100_000/len(piece)) // 25,000 tokens
			l := newTokenLimits(t, tenant.RateLimitConfig{GlobalTPM: 60_000}, 0)
			for i := range 3 {
				if refused := l.begins(l.call(prompt, 200)); refused != nil {
					t.Fatalf("call %d, beside %d that run: %v", i+1, i, refused)
				}
			}
			if refused := l.begins(l.call(prompt, 200)); refused == nil {
				t.Error("a fourth call is let through, beside three that hold more than the limit")
			}

			chosen := newTokenLimits(t, tenant.RateLimitConfig{GlobalTPM: 40_000, DefaultOutputTokens: 100}, 0)
			if refused := chosen.begins(chosen.call(prompt, 200)); (refused == nil) != (name == "prose") {
				t.Errorf("with default_output_tokens, under 40,000: %v", refused)
			}
		})
	}
}

// A key's own limit and the organization's for each key hold side by side, and GET /v1/key
// says the lower one.
func TestAKeysOwnTokenLimitBesideThatOfEachKey(t *testing.T) {
	for _, tc := range []struct{ own, each, chosen, want int }{
		{1000, 5000, 0, 1000}, {5000, 1000, 0, 1000}, {5000, 0, 0, 5000}, {0, 5000, 0, 5000},
		{5000, 1000, 100, 5000}, // by estimate the key's own replaces it
	} {
		rl := tenant.RateLimitConfig{Enabled: true, PerKeyTPM: tc.each, DefaultOutputTokens: tc.chosen}
		l := newTokenLimits(t, rl, tc.own)
		used := 0
		for used < 20000 {
			rc := l.call("hello", 0)
			if l.begins(rc) != nil {
				break
			}
			l.ends(rc, 500)
			used += 500
		}
		if used != tc.want {
			t.Errorf("%+v: refused after %d tokens", tc, used)
		}
		_, tpm := ratelimitplugin.LimitsOfKey(config.RateLimitConfig{Enabled: true}, &rl, l.key)
		if tpm != tc.want {
			t.Errorf("%+v: the key's info says %d", tc, tpm)
		}
	}
}

// What is left is counted from what was used, also when a call held more than the limit.
func TestTheTokensLeftAfterALargeCall(t *testing.T) {
	l := newTokenLimits(t, tenant.RateLimitConfig{GlobalTPM: 100000, PerKeyTPM: 5000}, 0)
	for i, want := range []string{"3900", "2800"} {
		rc := l.call("hello", 200000)
		if refused := l.begins(rc); refused != nil {
			t.Fatal(refused)
		}
		l.ends(rc, 1100)
		if h := headerMap(rc); h["x-ratelimit-limit-tokens"] != "5000" || h["x-ratelimit-remaining-tokens"] != want {
			t.Errorf("after call %d: %s of %s tokens are left, want %s of 5000", i+1, h["x-ratelimit-remaining-tokens"], h["x-ratelimit-limit-tokens"], want)
		}
	}
}

// A key's own tokens are counted by each replica for itself, as in v1.68: two replicas with
// one Redis refuse no call that they answered.
func TestAKeysOwnTokensAreCountedByEachReplica(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("set TEST_REDIS_ADDR to run two replicas with one Redis")
	}
	prefix := fmt.Sprintf("test:used-tokens:%d:", time.Now().UnixNano())
	replica := func() tokenLimits {
		client, err := redisstate.NewClient(redisstate.Config{Address: addr, Timeout: 2 * time.Second})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = client.Close() })
		local := ratelimitplugin.NewRateLimiter()
		t.Cleanup(local.Stop)
		return tokenLimitsOn(t, redisstate.NewRateLimiter(client, local, prefix), tenant.RateLimitConfig{}, config.AuthKeyConfig{RateLimitTPM: 1000}, 0)
	}
	one, other := replica(), replica()
	rc := one.call("hello", 32000)
	if refused := one.begins(rc); refused != nil {
		t.Fatal(refused)
	}
	one.ends(rc, 1100)
	if one.begins(one.call("hello", 32000)) == nil {
		t.Error("the replica that counted 1100 of 1000 tokens answers another call")
	}
	if refused := other.begins(other.call("hello", 32000)); refused != nil {
		t.Errorf("the other replica: %v", refused)
	}
}

// The limits of a key itself, and the node's for each key, have one count whatever the key
// calls: chats, embeddings and what the organization's limits do not count.
func TestAKeysOwnRequestsHaveOneCount(t *testing.T) {
	kinds := []string{"chat", "embedding", "speech", "image"}
	for name, tc := range map[string]struct {
		limits    tenant.RateLimitConfig
		own, node int
		field     string
	}{
		"its own":                        {tenant.RateLimitConfig{GlobalRPM: 1000}, 4, 0, "rate_limit_rpm"},
		"its own, tokens of the org":     {tenant.RateLimitConfig{GlobalTPM: 100000}, 4, 0, "rate_limit_rpm"},
		"its own, a limit by its name":   {tenant.RateLimitConfig{Keys: map[string]*tenant.RateLimitBucket{"k": {RPS: 1000}}}, 4, 0, "rate_limit_rpm"},
		"its own, by estimate":           {tenant.RateLimitConfig{GlobalRPM: 1000, DefaultOutputTokens: 1}, 4, 0, "rate_limit_rpm"},
		"its own, nothing of the org":    {tenant.RateLimitConfig{}, 4, 0, "rate_limit_rpm"},
		"the node's":                     {tenant.RateLimitConfig{GlobalRPM: 1000}, 0, 4, "rate_limiting.global_rpm"},
		"the node's, a limit of a team":  {tenant.RateLimitConfig{Teams: map[string]*tenant.RateLimitBucket{"team-1": {RPM: 1000}}}, 0, 4, "rate_limiting.global_rpm"},
		"the node's, nothing of the org": {tenant.RateLimitConfig{}, 0, 4, "rate_limiting.global_rpm"},
	} {
		for first := range kinds {
			t.Run(name+", "+kinds[first]+" first", func(t *testing.T) {
				l := tokenLimitsOf(t, tc.limits, config.AuthKeyConfig{RateLimitRPM: tc.own}, tc.node)
				for i := range 8 {
					rc := l.call("hello", 0)
					rc.Metadata["auth_key_name"] = "k"
					if rc.EndpointType = kinds[(first+i)%len(kinds)]; rc.EndpointType != "chat" {
						rc.Request = nil
					}
					refused := l.begins(rc)
					if (refused == nil) != (i < 4) || refused != nil && *refused.Param != tc.field {
						t.Fatalf("call %d, %s: %+v; want 4 answered", i, rc.EndpointType, refused)
					}
				}
			})
		}
	}

	l := tokenLimitsOf(t, tenant.RateLimitConfig{GlobalRPM: 1000}, config.AuthKeyConfig{RateLimitRPM: 20}, 0)
	var answered atomic.Int32
	var all sync.WaitGroup
	for i := range 80 {
		rc := l.call("hello", 0)
		if rc.EndpointType = kinds[i%len(kinds)]; rc.EndpointType != "chat" {
			rc.Request = nil
		}
		all.Go(func() {
			if l.begins(rc) == nil {
				answered.Add(1)
			}
		})
	}
	if all.Wait(); answered.Load() != 20 {
		t.Errorf("%d of 80 calls at once are answered, want 20", answered.Load())
	}
}

// A stream of /v1/completions that ended without any usage of the provider, as when its
// client left, keeps what it held, as in v1.68, and a key's own tokens do not count it. When
// the provider had reported the prompt, both count the usage.
func TestACompletionStreamThatIsLeft(t *testing.T) {
	estimated, measured := &models.Usage{TotalTokens: 20, Estimated: true}, &models.Usage{TotalTokens: 20}
	for name, tc := range map[string]struct {
		endpoint string
		stream   bool
		nothing  bool // is reported
		usage    *models.Usage
		limits   tenant.RateLimitConfig
		left     string // of 3000 tokens; "" for what it held
	}{
		"left":                    {"completion", true, true, estimated, tenant.RateLimitConfig{}, ""},
		"its prompt was reported": {"completion", true, false, estimated, tenant.RateLimitConfig{}, "2980"},
		"ended":                   {"completion", true, false, measured, tenant.RateLimitConfig{}, "2980"},
		"whole":                   {"completion", false, true, estimated, tenant.RateLimitConfig{}, "2980"},
		"a chat":                  {"chat", true, true, estimated, tenant.RateLimitConfig{}, "2980"},
		"it had to fit":           {"completion", true, true, estimated, tenant.RateLimitConfig{DefaultOutputTokens: 1}, "2980"},
	} {
		t.Run(name, func(t *testing.T) {
			tc.limits.GlobalTPM = 3000
			l := newTokenLimits(t, tc.limits, 0)
			rc := l.call("hello", 500)
			rc.EndpointType, rc.IsStream, rc.Flags.NoUsageReported = tc.endpoint, tc.stream, tc.nothing
			if refused := l.begins(rc); refused != nil {
				t.Fatal(refused)
			}
			held := headerMap(rc)["x-ratelimit-remaining-tokens"]
			rc.Response = &models.ChatCompletionResponse{Usage: tc.usage}
			l.plugin.ProcessResponse(t.Context(), rc)
			if tc.left == "" {
				tc.left = held
			}
			if left := headerMap(rc)["x-ratelimit-remaining-tokens"]; left != tc.left || held == "2980" {
				t.Errorf("%s of 3000 tokens are left, want %s; it held to %s", left, tc.left, held)
			}
		})
	}
	for _, nothing := range []bool{true, false} {
		l := newTokenLimits(t, tenant.RateLimitConfig{}, 3000)
		rc := l.call("hello", 500)
		rc.EndpointType, rc.IsStream, rc.Flags.NoUsageReported = "completion", true, nothing
		if refused := l.begins(rc); refused != nil {
			t.Fatal(refused)
		}
		rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{TotalTokens: 4000, Estimated: true}}
		l.plugin.ProcessResponse(t.Context(), rc)
		if refused := l.begins(l.call("hello", 500)); (refused == nil) != nothing {
			t.Errorf("nothing reported = %t: after 4000 of a key's own 3000 tokens: %v", nothing, refused)
		}
	}
}

// What is left of a key's own tokens is said again when the call is done.
func TestTheTokensLeftOfAKeysOwnLimit(t *testing.T) {
	l := newTokenLimits(t, tenant.RateLimitConfig{GlobalRPM: 100}, 3000)
	for i, want := range []string{"2300", "1600", "900", "200", "0"} {
		rc := l.call("hello", 32000)
		if refused := l.begins(rc); refused != nil {
			t.Fatal(refused)
		}
		l.ends(rc, 700)
		if h := headerMap(rc); h["x-ratelimit-limit-tokens"] != "3000" || h["x-ratelimit-remaining-tokens"] != want || rc.Metadata["ratelimit_tokens_remaining"] != want {
			t.Errorf("after call %d: %s of %s are left, want %s", i+1, h["x-ratelimit-remaining-tokens"], h["x-ratelimit-limit-tokens"], want)
		}
	}
	l = newTokenLimits(t, tenant.RateLimitConfig{GlobalTPM: 9000}, 3000) // the organization's are in the headers then
	rc := l.call("hello", 32000)
	if refused := l.begins(rc); refused != nil {
		t.Fatal(refused)
	}
	l.ends(rc, 700)
	if h := headerMap(rc); h["x-ratelimit-limit-tokens"] != "9000" || h["x-ratelimit-remaining-tokens"] != "8300" {
		t.Errorf("beside the organization's limit: %s of %s are left, want 8300 of 9000", h["x-ratelimit-remaining-tokens"], h["x-ratelimit-limit-tokens"])
	}
}
