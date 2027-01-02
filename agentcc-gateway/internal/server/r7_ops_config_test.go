package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	r7ConfigAdmin       = "r7-ops-config-admin-token-0123456789abcdef0123456789abcdef"
	r7ConfigProviderKey = "sk-r7-ops-operator-provider-key-must-never-show"
	r7ConfigWebhook     = "r7-ops-webhook-secret-must-never-show"
	r7ConfigCPToken     = "r7-ops-control-plane-token-must-never-show"
)

// r7ConfigServer is a gateway with the settings the console's Settings cards
// show set to values a default would not give.
func r7ConfigServer(t *testing.T, mutate func(*config.Config)) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Admin.Token = r7ConfigAdmin
	cfg.Server.Port = 18080
	cfg.Server.Host = "127.0.0.2"
	cfg.Server.ReadTimeout = 61 * time.Second
	cfg.Server.WriteTimeout = 301 * time.Second
	cfg.Server.IdleTimeout = 121 * time.Second
	cfg.Server.MaxRequestTimeout = 299 * time.Second
	cfg.Logging.Level = "debug"
	cfg.Logging.RequestLogging.Enabled = true
	cfg.Logging.RequestLogging.IncludeBodies = true
	cfg.Privacy.DefaultContentMode = "metadata"
	cfg.ControlPlane.AdminToken = r7ConfigCPToken
	cfg.ControlPlane.WebhookSecret = r7ConfigWebhook
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: "http://127.0.0.1:9", APIKey: r7ConfigProviderKey, APIFormat: "openai", Models: []string{"gpt-4o"}}
	if mutate != nil {
		mutate(cfg)
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv
}

func r7GetConfig(t *testing.T, srv *Server) (map[string]json.RawMessage, string) {
	t.Helper()
	req := httptest.NewRequest(http.MethodGet, "/-/config", nil)
	req.Header.Set("Authorization", "Bearer "+r7ConfigAdmin)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("GET /-/config -> %d %s", w.Code, w.Body.String())
	}
	var out map[string]json.RawMessage
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil {
		t.Fatalf("GET /-/config body %q: %v", w.Body.String(), err)
	}
	return out, w.Body.String()
}

// TestR7ConfigEndpointFields: GET /-/config carries the server timeouts, the
// logging flags and the batch facts the console's Settings cards show
// and no secret.
func TestR7ConfigEndpointFields(t *testing.T) {
	srv := r7ConfigServer(t, nil)
	out, raw := r7GetConfig(t, srv)

	var server struct {
		Port                int    `json:"port"`
		Host                string `json:"host"`
		ReadTimeoutMS       *int64 `json:"read_timeout_ms"`
		WriteTimeoutMS      *int64 `json:"write_timeout_ms"`
		IdleTimeoutMS       *int64 `json:"idle_timeout_ms"`
		MaxRequestTimeoutMS *int64 `json:"max_request_timeout_ms"`
	}
	if err := json.Unmarshal(out["server"], &server); err != nil {
		t.Fatalf("server block %s: %v", out["server"], err)
	}
	if server.Port != 18080 || server.Host != "127.0.0.2" {
		t.Errorf("server port/host = %d %q, want 18080 127.0.0.2", server.Port, server.Host)
	}
	for name, got := range map[string]*int64{
		"read_timeout_ms": server.ReadTimeoutMS, "write_timeout_ms": server.WriteTimeoutMS,
		"idle_timeout_ms": server.IdleTimeoutMS, "max_request_timeout_ms": server.MaxRequestTimeoutMS,
	} {
		want := map[string]int64{"read_timeout_ms": 61000, "write_timeout_ms": 301000, "idle_timeout_ms": 121000, "max_request_timeout_ms": 299000}[name]
		if got == nil || *got != want {
			t.Errorf("server.%s = %v, want %d (in %s)", name, got, want, out["server"])
		}
	}

	var logging struct {
		Level          *string `json:"level"`
		RequestLogging *bool   `json:"request_logging"`
		IncludeBodies  *bool   `json:"include_bodies"`
		ContentMode    *string `json:"content_mode"`
	}
	if err := json.Unmarshal(out["logging"], &logging); err != nil {
		t.Fatalf("logging block %s: %v", out["logging"], err)
	}
	if logging.Level == nil || *logging.Level != "debug" || logging.RequestLogging == nil || !*logging.RequestLogging ||
		logging.IncludeBodies == nil || !*logging.IncludeBodies || logging.ContentMode == nil || *logging.ContentMode != "metadata" {
		t.Errorf("logging = %s, want level debug, request_logging true, include_bodies true, content_mode metadata", out["logging"])
	}

	var batch struct {
		Storage               *string `json:"storage"`
		DefaultMaxConcurrency *int    `json:"default_max_concurrency"`
		MaxBodyBytes          *int    `json:"max_body_bytes"`
		ResultRetentionS      *int    `json:"result_retention_s"`
	}
	if err := json.Unmarshal(out["batch"], &batch); err != nil {
		t.Fatalf("batch block %s: %v", out["batch"], err)
	}
	if batch.Storage == nil || *batch.Storage != "memory" || batch.DefaultMaxConcurrency == nil || *batch.DefaultMaxConcurrency != 10 ||
		batch.MaxBodyBytes == nil || *batch.MaxBodyBytes != 10485760 || batch.ResultRetentionS == nil || *batch.ResultRetentionS != 3600 {
		t.Errorf("batch = %s, want storage memory, default_max_concurrency 10, max_body_bytes 10485760, result_retention_s 3600", out["batch"])
	}

	for _, secret := range []string{r7ConfigAdmin, r7ConfigProviderKey, r7ConfigWebhook, r7ConfigCPToken} {
		if strings.Contains(raw, secret) {
			t.Errorf("GET /-/config carries a secret: %q in %s", secret, raw)
		}
	}

	// Request logging off and no content mode set read as such.
	srv = r7ConfigServer(t, func(c *config.Config) {
		c.Logging.RequestLogging.Enabled = false
		c.Logging.RequestLogging.IncludeBodies = false
		c.Privacy.DefaultContentMode = ""
	})
	out, _ = r7GetConfig(t, srv)
	if err := json.Unmarshal(out["logging"], &logging); err != nil {
		t.Fatal(err)
	}
	if *logging.RequestLogging || *logging.IncludeBodies || *logging.ContentMode != "full" {
		t.Errorf("logging with request logging off and no default content mode = %s, want request_logging false, include_bodies false, content_mode full", out["logging"])
	}
}

// TestR7OrgSectionsEnforced: org_sections_enforced is exactly what the server
// was told the node installed, and absent when nothing told it
// (the console reads an absent field as "enforcement unknown").
func TestR7OrgSectionsEnforced(t *testing.T) {
	srv := r7ConfigServer(t, nil)
	out, _ := r7GetConfig(t, srv)
	if v, ok := out["org_sections_enforced"]; ok {
		t.Errorf("org_sections_enforced = %s on a server nothing told; want the field absent", v)
	}

	srv.SetOrgSectionsEnforced([]string{})
	out, _ = r7GetConfig(t, srv)
	if v := string(out["org_sections_enforced"]); v != "[]" {
		t.Errorf("org_sections_enforced with no org plugin = %q, want []", v)
	}

	want := []string{"alerting", "budgets", "ip_acl", "rate_limiting", "tool_policy"}
	srv.SetOrgSectionsEnforced(want)
	want[0] = "changed by the caller" // the server keeps its own copy
	out, _ = r7GetConfig(t, srv)
	var got []string
	if err := json.Unmarshal(out["org_sections_enforced"], &got); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(got, []string{"alerting", "budgets", "ip_acl", "rate_limiting", "tool_policy"}) {
		t.Errorf("org_sections_enforced = %v", got)
	}
}

// TestOME1444_ConfigEndpointReportsEffectiveMCPAndTools verifies GET /-/config
// explicitly reports effective MCP and tools enablement plus managed-server
// count for live operator readback without leaking secrets.
func TestOME1444_ConfigEndpointReportsEffectiveMCPAndTools(t *testing.T) {
	srv := r7ConfigServer(t, func(c *config.Config) {
		c.MCP.Enabled = true
		c.MCP.VirtualServersEnabled = true
		c.MCP.CatalogEnabled = true
		c.MCP.UpstreamOAuthEnabled = true
		c.MCP.ManagedServers = map[string]config.ManagedMCPServerConfig{
			"search": {URL: "https://search.example.com/mcp"},
		}
		c.Tools.Enabled = true
	})
	out, raw := r7GetConfig(t, srv)

	var mcpBlock struct {
		Enabled               *bool `json:"enabled"`
		VirtualServersEnabled *bool `json:"virtual_servers_enabled"`
		CatalogEnabled        *bool `json:"catalog_enabled"`
		UpstreamOAuthEnabled  *bool `json:"upstream_oauth_enabled"`
		ClientOAuthEnabled    *bool `json:"client_oauth_enabled"`
		K2AppsEnabled         *bool `json:"k2_apps_enabled"`
		ManagedServersCount   *int  `json:"managed_servers_count"`
	}
	if err := json.Unmarshal(out["mcp"], &mcpBlock); err != nil {
		t.Fatalf("mcp block %s: %v", out["mcp"], err)
	}
	if mcpBlock.Enabled == nil || !*mcpBlock.Enabled ||
		mcpBlock.VirtualServersEnabled == nil || !*mcpBlock.VirtualServersEnabled ||
		mcpBlock.CatalogEnabled == nil || !*mcpBlock.CatalogEnabled ||
		mcpBlock.UpstreamOAuthEnabled == nil || !*mcpBlock.UpstreamOAuthEnabled ||
		mcpBlock.ClientOAuthEnabled == nil || *mcpBlock.ClientOAuthEnabled ||
		mcpBlock.K2AppsEnabled == nil || *mcpBlock.K2AppsEnabled ||
		mcpBlock.ManagedServersCount == nil || *mcpBlock.ManagedServersCount != 1 {
		t.Fatalf("unexpected mcp block: %s", out["mcp"])
	}

	var toolsBlock struct {
		Enabled *bool `json:"enabled"`
	}
	if err := json.Unmarshal(out["tools"], &toolsBlock); err != nil {
		t.Fatalf("tools block %s: %v", out["tools"], err)
	}
	if toolsBlock.Enabled == nil || !*toolsBlock.Enabled {
		t.Fatalf("unexpected tools block: %s", out["tools"])
	}
	if strings.Contains(raw, "https://search.example.com/mcp") {
		t.Fatalf("GET /-/config must not leak managed server URLs: %s", raw)
	}
}

func TestConfigEndpointReportsDeploymentProfileAndTriggersWithoutSecrets(t *testing.T) {
	srv := r7ConfigServer(t, func(c *config.Config) {
		c.Admin.TriggerAdminTokenSHA256 = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
		c.Server.ConnectorTriggerPublicURL = "https://triggers.example.com"
	})
	out, raw := r7GetConfig(t, srv)

	var profile string
	if err := json.Unmarshal(out["deployment_profile"], &profile); err != nil {
		t.Fatalf("deployment_profile %s: %v", out["deployment_profile"], err)
	}
	if profile != "self-hosted" {
		t.Fatalf("deployment_profile = %q, want %q", profile, "self-hosted")
	}

	var triggersBlock struct {
		Enabled *bool `json:"enabled"`
	}
	if err := json.Unmarshal(out["triggers"], &triggersBlock); err != nil {
		t.Fatalf("triggers block %s: %v", out["triggers"], err)
	}
	if triggersBlock.Enabled == nil || !*triggersBlock.Enabled {
		t.Fatalf("unexpected triggers block: %s", out["triggers"])
	}
	if strings.Contains(raw, "triggers.example.com") || strings.Contains(raw, "0123456789abcdef") {
		t.Fatalf("GET /-/config leaked trigger config details: %s", raw)
	}
}
