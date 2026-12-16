package tenancy

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type hostSelectorCatalog struct{}

func (hostSelectorCatalog) CredentialParts(app, provider string) (string, []credtemplate.Declared, bool) {
	if app+"/"+provider != "weav/api-key" {
		return "", nil, false
	}
	return "1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Authorization", Prefix: "Bearer ", Secret: true},
		{In: credtemplate.InHeader, Name: "X-Weav-Cluster-Url", Customer: true, Host: &credtemplate.HostRule{Hosts: []string{"weav.cloud"}}},
	}, true
}

// A config that reaches the pool with a host selector off the vendor's
// domains (the control-plane sync skips the admin PUT's check) is refused
// there, fail closed, naming the part and never the value.
func TestPoolRefusesAHostSelectorOffTheVendorsDomains(t *testing.T) {
	const bad = "https://abc123.evil.example.net"
	body, _ := json.Marshal(map[string]any{"meta": map[string]any{"version": 1}, "mcp": map[string]any{
		"enabled": true, "servers": map[string]any{"weav": map[string]any{
			"url": "https://agents.weav.example.com/mcp", "catalog_ref": "weav/api-key@1.0.0",
			"part_values": map[string]string{"X-Weav-Cluster-Url": bad},
			"credential": map[string]any{"mode": "shared", "credential_id": "cred_weav",
				"secret": map[string]any{"type": "bearer", "header": "Authorization", "value": "test-weav-key-not-real"}}}}}})
	var cfg tenant.OrgConfig
	if err := json.Unmarshal(body, &cfg); err != nil {
		t.Fatal(err)
	}
	store := tenant.NewStore()
	store.Set("org-weav", &cfg)
	m := New(Options{Store: store, Catalog: hostSelectorCatalog{}, MCP: config.MCPConfig{CatalogEnabled: true}, InitialWait: 10 * time.Second,
		Deps: func() *mcp.Deps {
			return &mcp.Deps{ClientFactory: mcp.DefaultClientFactory, Builtins: mcp.NewBuiltinRegistry(), ManagedServers: noManaged{}}
		}})
	defer func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = m.Close(ctx)
	}()
	_, _, err := m.Resolve("org-weav")
	if !errors.Is(err, ErrNoLastKnownGood) || !strings.Contains(err.Error(), "part_values") ||
		strings.Contains(err.Error(), "evil") || strings.Contains(err.Error(), "abc123") {
		t.Fatalf("Resolve err %v; want ErrNoLastKnownGood naming part_values, without the value", err)
	}
}
