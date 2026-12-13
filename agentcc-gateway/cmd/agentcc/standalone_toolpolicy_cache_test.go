package main

import (
	"context"
	"encoding/json"
	"path/filepath"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func makeToolChatRequestContext(orgID, toolName string) *models.RequestContext {
	rc := makeChatRequestContext(orgID, "run the tool")
	rc.Metadata[tenant.MetadataKeyOrgID] = orgID
	rc.Model = "gpt-4o-mini"
	rc.Request.Tools = []models.Tool{
		{
			Type: "function",
			Function: models.ToolFunction{
				Name:        toolName,
				Description: "test tool",
			},
		},
	}
	return rc
}

func responseHeaderValue(rc *models.RequestContext, key string) string {
	for _, h := range rc.ResponseHeaders() {
		if h.Name == key {
			return h.Value
		}
	}
	return ""
}

func TestStandaloneOrgToolPolicyStockConfig(t *testing.T) {
	cfgPath := filepath.Join("..", "..", "config.example.yaml")
	cfg, err := config.Load(cfgPath)
	if err != nil {
		t.Fatalf("config.Load(%q): %v", cfgPath, err)
	}
	if !cfg.ToolPolicy.Enabled {
		t.Fatalf("stock config.example.yaml must have tool_policy.enabled=true")
	}
	if len(cfg.ToolPolicy.Allow) != 0 || len(cfg.ToolPolicy.Deny) != 0 {
		t.Fatalf("stock config.example.yaml must have 0 hardcoded tool_policy rules, got allow=%d deny=%d", len(cfg.ToolPolicy.Allow), len(cfg.ToolPolicy.Deny))
	}

	store := tenant.NewStore()
	store.Set("org-tp-a", &tenant.OrgConfig{
		ToolPolicy: &tenant.ToolPolicyConfig{
			Enabled:       true,
			DefaultAction: "reject",
			Deny:          []string{"delete_records"},
		},
	})

	plugin := buildToolPolicyPlugin(cfg, store)
	if plugin == nil {
		t.Fatalf("expected tool_policy plugin to be wired under stock config.example.yaml")
	}

	deniedRC := makeToolChatRequestContext("org-tp-a", "delete_records")
	res := plugin.ProcessRequest(context.Background(), deniedRC)
	if res.Action != pipeline.ShortCircuit {
		t.Fatalf("expected ShortCircuit for denied tool delete_records, got action=%v err=%v", res.Action, res.Error)
	}
	if res.Error == nil || res.Error.Status < 400 || res.Error.Status >= 500 {
		t.Fatalf("expected 4xx error for denied tool, got %+v", res.Error)
	}

	allowedRC := makeToolChatRequestContext("org-tp-a", "list_records")
	res = plugin.ProcessRequest(context.Background(), allowedRC)
	if res.Action != pipeline.Continue {
		t.Fatalf("expected Continue for allowed tool, got action=%v err=%v", res.Action, res.Error)
	}

	otherOrgRC := makeToolChatRequestContext("org-unconfigured", "delete_records")
	res = plugin.ProcessRequest(context.Background(), otherOrgRC)
	if res.Action != pipeline.Continue {
		t.Fatalf("expected Continue for unconfigured org, got action=%v err=%v", res.Action, res.Error)
	}
}

func TestOrgToolPolicyWiredWhenNodeSwitchDisabled(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.ToolPolicy.Enabled = false

	store := tenant.NewStore()
	store.Set("org-tp-node-off", &tenant.OrgConfig{
		ToolPolicy: &tenant.ToolPolicyConfig{
			Enabled:       true,
			DefaultAction: "reject",
			Deny:          []string{"delete_records"},
		},
	})

	plugin := buildToolPolicyPlugin(cfg, store)
	if plugin == nil {
		t.Fatalf("expected tool_policy plugin to be wired when tenantStore is non-nil even if cfg.ToolPolicy.Enabled=false")
	}

	deniedRC := makeToolChatRequestContext("org-tp-node-off", "delete_records")
	res := plugin.ProcessRequest(context.Background(), deniedRC)
	if res.Action != pipeline.ShortCircuit {
		t.Fatalf("expected ShortCircuit for org-denied tool when node switch is off, got action=%v err=%v", res.Action, res.Error)
	}
}

func TestStandaloneOrgCacheStockConfig(t *testing.T) {
	cfgPath := filepath.Join("..", "..", "config.example.yaml")
	cfg, err := config.Load(cfgPath)
	if err != nil {
		t.Fatalf("config.Load(%q): %v", cfgPath, err)
	}
	if !cfg.Cache.Enabled {
		t.Fatalf("stock config.example.yaml must have cache.enabled=true")
	}

	store := tenant.NewStore()
	store.Set("org-cache-a", &tenant.OrgConfig{
		Cache: &tenant.CacheConfig{
			Enabled:    true,
			DefaultTTL: 60,
		},
	})

	plugin, err := buildCachePlugin(cfg, store, nil)
	if err != nil {
		t.Fatalf("buildCachePlugin: %v", err)
	}
	if plugin == nil {
		t.Fatalf("expected cache plugin to be wired under stock config.example.yaml")
	}

	// First request: MISS, then store response.
	rc1 := makeChatRequestContext("org-cache-a", "what is 2+2?")
	rc1.Metadata[tenant.MetadataKeyOrgID] = "org-cache-a"
	rc1.Model = "gpt-4o-mini"
	res1 := plugin.ProcessRequest(context.Background(), rc1)
	if res1.Action != pipeline.Continue {
		t.Fatalf("expected Continue on first request (cache miss), got %v", res1.Action)
	}
	rc1.Response = &models.ChatCompletionResponse{
		ID:     "resp-cache-1",
		Object: "chat.completion",
		Model:  "gpt-4o-mini",
		Choices: []models.Choice{
			{
				Index: 0,
				Message: models.Message{
					Role:    "assistant",
					Content: json.RawMessage(`"4"`),
				},
			},
		},
	}
	_ = plugin.ProcessResponse(context.Background(), rc1)

	// Second identical request: HIT.
	rc2 := makeChatRequestContext("org-cache-a", "what is 2+2?")
	rc2.Metadata[tenant.MetadataKeyOrgID] = "org-cache-a"
	rc2.Model = "gpt-4o-mini"
	res2 := plugin.ProcessRequest(context.Background(), rc2)
	if res2.Action != pipeline.ShortCircuit {
		t.Fatalf("expected ShortCircuit on cached repeat request, got action=%v", res2.Action)
	}
	if rc2.Response == nil || rc2.Response.ID != "resp-cache-1" {
		t.Fatalf("expected cached response resp-cache-1, got %+v", rc2.Response)
	}
	if got := responseHeaderValue(rc2, cacheplugin.HeaderCacheStatus); got != "HIT" {
		t.Fatalf("expected %s=HIT, got %q", cacheplugin.HeaderCacheStatus, got)
	}

	// Different org must never hit org-cache-a's cached entry (tenant isolation).
	rcOther := makeChatRequestContext("org-cache-other", "what is 2+2?")
	rcOther.Metadata[tenant.MetadataKeyOrgID] = "org-cache-other"
	rcOther.Model = "gpt-4o-mini"
	resOther := plugin.ProcessRequest(context.Background(), rcOther)
	if resOther.Action != pipeline.Continue {
		t.Fatalf("expected Continue for different org, got %v", resOther.Action)
	}
	if got := responseHeaderValue(rcOther, cacheplugin.HeaderCacheStatus); got != "MISS" {
		t.Fatalf("expected %s=MISS for different org, got %q", cacheplugin.HeaderCacheStatus, got)
	}

	// Org with caching disabled skips caching cleanly.
	rcDisabled := makeChatRequestContext("org-cache-off", "what is 2+2?")
	rcDisabled.Metadata[tenant.MetadataKeyOrgID] = "org-cache-off"
	rcDisabled.Metadata["org_cache_disabled"] = "true"
	rcDisabled.Model = "gpt-4o-mini"
	resDisabled := plugin.ProcessRequest(context.Background(), rcDisabled)
	if resDisabled.Action != pipeline.Continue {
		t.Fatalf("expected Continue for cache-disabled org, got %v", resDisabled.Action)
	}
	if got := responseHeaderValue(rcDisabled, cacheplugin.HeaderCacheStatus); got != "BYPASS" {
		t.Fatalf("expected %s=BYPASS for cache-disabled org, got %q", cacheplugin.HeaderCacheStatus, got)
	}
}

func TestOrgCacheWiredWhenOmittedButHonorsExplicitDisable(t *testing.T) {
	store := tenant.NewStore()
	store.Set("org-cache-omitted", &tenant.OrgConfig{
		Cache: &tenant.CacheConfig{
			Enabled:    true,
			DefaultTTL: 60,
		},
	})

	// Omitted cache block (DefaultConfig with Enabled=false, ExplicitlyDisabled=false)
	// still wires cache when tenantStore is non-nil.
	cfgOmitted := config.DefaultConfig()
	cfgOmitted.Cache.Enabled = false
	cfgOmitted.Cache.ExplicitlyDisabled = false
	p, err := buildCachePlugin(cfgOmitted, store, nil)
	if err != nil {
		t.Fatalf("buildCachePlugin(omitted): %v", err)
	}
	if p == nil {
		t.Fatalf("expected cache plugin when cache block is omitted and tenantStore is non-nil")
	}

	// Explicit cache.enabled: false in YAML must be honored.
	cfgExplicitOff := config.DefaultConfig()
	cfgExplicitOff.Cache.Enabled = false
	cfgExplicitOff.Cache.ExplicitlyDisabled = true
	pOff, err := buildCachePlugin(cfgExplicitOff, store, nil)
	if err != nil {
		t.Fatalf("buildCachePlugin(explicitly disabled): %v", err)
	}
	if pOff != nil {
		t.Fatalf("expected nil cache plugin when cache.enabled: false is explicitly configured")
	}
}
