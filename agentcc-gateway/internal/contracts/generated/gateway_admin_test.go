package generated_test

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestOrgConfigContractRoundTripsIntoGatewayTenantConfig(t *testing.T) {
	path := filepath.Join("..", "..", "..", "..", "futureagi", "agentcc", "tests", "fixtures", "gateway_org_config.full.json")
	body, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read fixture: %v", err)
	}

	var contract gatewayadmin.OrgConfig
	if err := json.Unmarshal(body, &contract); err != nil {
		t.Fatalf("decode generated contract DTO: %v", err)
	}

	encoded, err := json.Marshal(contract)
	if err != nil {
		t.Fatalf("encode generated contract DTO: %v", err)
	}

	var runtime tenant.OrgConfig
	if err := json.Unmarshal(encoded, &runtime); err != nil {
		t.Fatalf("decode gateway runtime tenant config: %v", err)
	}

	openai := runtime.Providers["openai"]
	if openai == nil {
		t.Fatal("expected openai provider")
	}
	if openai.APIKey != "sk-test-openai" {
		t.Fatalf("provider api key mismatch: %q", openai.APIKey)
	}
	emptyPrefix := ""
	contract.Providers["openai"].APIPathPrefix = &emptyPrefix
	encoded, err = json.Marshal(contract)
	if err != nil {
		t.Fatalf("encode generated contract with path prefix: %v", err)
	}
	if err := json.Unmarshal(encoded, &runtime); err != nil {
		t.Fatalf("decode gateway runtime path prefix: %v", err)
	}
	if got := runtime.Providers["openai"].APIPathPrefix; got == nil || *got != "" {
		t.Fatalf("provider api path prefix mismatch: %#v", got)
	}
	if runtime.Routing == nil || runtime.Routing.Strategy != "weighted" {
		t.Fatalf("routing strategy mismatch: %#v", runtime.Routing)
	}
	if runtime.Budgets == nil || !runtime.Budgets.Enabled || !runtime.Budgets.HardLimit {
		t.Fatalf("budget config mismatch: %#v", runtime.Budgets)
	}
	teamBudget := runtime.Budgets.Teams["engineering"]
	if teamBudget == nil || teamBudget.Hard == nil || *teamBudget.Hard {
		t.Fatalf("team budget hard flag mismatch: %#v", teamBudget)
	}
	if runtime.MCP == nil || runtime.MCP.Servers["github"] == nil {
		t.Fatalf("mcp server missing: %#v", runtime.MCP)
	}
}

func TestMultiScopeRateLimitConfigRoundTripsIntoTenantConfig(t *testing.T) {
	raw := []byte(`{
		"rate_limiting": {
			"enabled": true,
			"global_rpm": 1000,
			"global_tpm": 250000,
			"global_rps": 50,
			"global_max_concurrent": 40,
			"default_output_tokens": 2048,
			"per_key_rpm": 100,
			"per_key_tpm": 20000,
			"per_key_max_parallel": 5,
			"defaults": {
				"team": {"rpm": 400, "tpm": 100000, "rps": 20, "max_concurrent": 15},
				"key": {"rps": 10},
				"user": {"rpm": 30, "tpm": 5000, "rps": 2, "max_concurrent": 2},
				"model": {"rpm": 200, "tpm": 80000, "rps": 15, "max_concurrent": 10},
				"provider": {"rpm": 500, "tpm": 150000, "rps": 25, "max_concurrent": 20}
			},
			"teams": {"eng": {"rpm": 600, "max_concurrent": 25}},
			"keys": {"gk_vip": {"rpm": 300, "tpm": 60000}},
			"users": {"u_heavy": {"rpm": 10}},
			"models": {"gpt-5": {"tpm": 40000, "max_concurrent": 4}},
			"providers": {"openai": {"rpm": 300, "rps": 10, "max_concurrent": 12}}
		}
	}`)

	var contract gatewayadmin.OrgConfig
	if err := json.Unmarshal(raw, &contract); err != nil {
		t.Fatalf("decode contract: %v", err)
	}
	encoded, err := json.Marshal(contract)
	if err != nil {
		t.Fatalf("encode contract: %v", err)
	}
	var runtime tenant.OrgConfig
	if err := json.Unmarshal(encoded, &runtime); err != nil {
		t.Fatalf("decode runtime: %v", err)
	}
	rl := runtime.RateLimiting
	if rl == nil || !rl.Enabled {
		t.Fatalf("rate_limiting missing: %#v", rl)
	}
	org := rl.EffectiveOrgBucket()
	if org != (tenant.RateLimitBucket{RPM: 1000, TPM: 250000, RPS: 50, MaxConcurrent: 40}) {
		t.Fatalf("org bucket = %+v", org)
	}
	if got := rl.EffectiveDefaultOutputTokens(); got != 2048 {
		t.Fatalf("default_output_tokens = %d, want 2048", got)
	}
	// Key inherits legacy per_key_rpm/tpm/max_parallel plus defaults.key.rps, overridden by keys["gk_vip"].
	vip := rl.ResolveBucket(tenant.RateLimitScopeKey, "gk_vip")
	if vip != (tenant.RateLimitBucket{RPM: 300, TPM: 60000, RPS: 10, MaxConcurrent: 5}) {
		t.Fatalf("vip key bucket = %+v", vip)
	}
	// Team override merges over defaults.team.
	eng := rl.ResolveBucket(tenant.RateLimitScopeTeam, "eng")
	if eng != (tenant.RateLimitBucket{RPM: 600, TPM: 100000, RPS: 20, MaxConcurrent: 25}) {
		t.Fatalf("eng team bucket = %+v", eng)
	}
	// Provider override merges over defaults.provider.
	openai := rl.ResolveBucket(tenant.RateLimitScopeProvider, "openai")
	if openai != (tenant.RateLimitBucket{RPM: 300, TPM: 150000, RPS: 10, MaxConcurrent: 12}) {
		t.Fatalf("openai provider bucket = %+v", openai)
	}
}
