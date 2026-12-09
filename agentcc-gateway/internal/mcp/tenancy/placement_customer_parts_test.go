package tenancy

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/cmd/agentcc-mcpmock/mcpmock"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// customerCatalog is a catalog with one provider whose record declares a
// customer-set header beside its bearer key.
type customerCatalog struct{}

func (customerCatalog) CredentialParts(app, provider string) (string, []credtemplate.Declared, bool) {
	if app+"/"+provider != "orgish/api-key" {
		return "", nil, false
	}
	return "1.0.0", []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Authorization", Prefix: "Bearer ", Secret: true},
		{In: credtemplate.InHeader, Name: "x-org-id", Customer: true},
	}, true
}

type customerLogSink struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (s *customerLogSink) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.buf.Write(p)
}

func (s *customerLogSink) String() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.buf.String()
}

// TestCustomerPartsReachTheUpstreamFromTheServersPartValues: a server added
// from a provider with a customer-set part (catalog_ref, with the
// org config's part_values) sends the key and the value on every request
// of the session, through the pool's real client. A server with no value
// for the part, or one the provider does not declare, is refused (fail
// closed) before anything is sent, naming the part and never a value; no
// log or server status holds a value.
func TestCustomerPartsReachTheUpstreamFromTheServersPartValues(t *testing.T) {
	const key = "test-orgish-key-not-real-5b1e"
	const orgID = "acme-org-7f3a"
	logs := &customerLogSink{}
	old := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(old)

	fix, err := mcpmock.LoadFixtures("../../../scripts/scenarios/fixtures/mcp/common")
	if err != nil {
		t.Fatal(err)
	}
	era, err := mcpmock.ParseEra("2025-06-18")
	if err != nil {
		t.Fatal(err)
	}
	mock, err := mcpmock.New(mcpmock.Config{Era: era, Auth: "none", Path: "/mcp", ServerName: "orgish"}, fix)
	if err != nil {
		t.Fatal(err)
	}
	var mu sync.Mutex
	served, wrong := 0, 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		auth, org := r.Header.Values("Authorization"), r.Header.Values("X-Org-Id")
		mu.Lock()
		if len(auth) != 1 || auth[0] != "Bearer "+key || len(org) != 1 || org[0] != orgID {
			wrong++
			mu.Unlock()
			http.Error(w, "missing or wrong parts", http.StatusUnauthorized)
			return
		}
		served++
		mu.Unlock()
		mock.Handler().ServeHTTP(w, r)
	}))
	defer srv.Close()

	orgConfig := func(partValues map[string]string) *tenant.OrgConfig {
		server := map[string]any{"url": srv.URL + "/mcp", "catalog_ref": "orgish/api-key@1.0.0",
			"credential": map[string]any{"mode": "shared", "credential_id": "cred_orgish",
				"secret": map[string]any{"type": "bearer", "header": "Authorization", "value": key}}}
		if partValues != nil {
			server["part_values"] = partValues
		}
		body, _ := json.Marshal(map[string]any{"meta": map[string]any{"version": 1},
			"mcp": map[string]any{"enabled": true, "servers": map[string]any{"orgish": server}}})
		var cfg tenant.OrgConfig
		if err := json.Unmarshal(body, &cfg); err != nil {
			t.Fatal(err)
		}
		return &cfg
	}
	store := tenant.NewStore()
	store.Set("org-ok", orgConfig(map[string]string{"x-org-id": orgID}))
	store.Set("org-missing", orgConfig(nil))
	store.Set("org-unknown", orgConfig(map[string]string{"x-org-id": orgID, "x-extra": "extra-test-value"}))
	m := New(Options{Store: store, Catalog: customerCatalog{}, MCP: config.MCPConfig{CatalogEnabled: true}, InitialWait: 10 * time.Second,
		Deps: func() *mcp.Deps {
			return &mcp.Deps{ClientFactory: mcp.DefaultClientFactory, Builtins: mcp.NewBuiltinRegistry(), ManagedServers: noManaged{}}
		}})
	defer func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = m.Close(ctx)
	}()

	_, pool, err := m.Resolve("org-ok")
	if err != nil {
		t.Fatalf("org-ok: %v", strings.ReplaceAll(err.Error(), key, "<key>"))
	}
	uc, err := pool.Client("orgish", "", mcp.AuthOverride{})
	if err != nil {
		t.Fatalf("the pool has no client for orgish: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	res, err := uc.CallTool(ctx, "echo", json.RawMessage(`{"text":"hi"}`), mcp.CallOptions{})
	cancel()
	if err != nil || !strings.Contains(string(res), "hi") {
		t.Fatalf("tools/call through the pool: %s, %v", res, err)
	}
	mu.Lock()
	if served < 2 || wrong != 0 {
		t.Errorf("the upstream served %d requests with the key and the org ID, and refused %d", served, wrong)
	}
	mu.Unlock()
	status, err := json.Marshal(pool.Servers())
	if err != nil {
		t.Fatal(err)
	}
	for _, v := range []string{key, orgID} {
		if strings.Contains(string(status), v) {
			t.Errorf("the pool's server status carries a value")
		}
	}

	for org, want := range map[string]string{"org-missing": "part_values", "org-unknown": "part_values"} {
		_, _, err := m.Resolve(org)
		if !errors.Is(err, ErrNoLastKnownGood) || !strings.Contains(err.Error(), want) ||
			strings.Contains(err.Error(), key) || strings.Contains(err.Error(), "extra-test-value") || strings.Contains(err.Error(), orgID) {
			t.Errorf("%s: Resolve err %v; want ErrNoLastKnownGood naming %s, without a value", org, fmt.Sprint(err), want)
		}
	}
	for _, v := range []string{key, orgID, "extra-test-value"} {
		if strings.Contains(logs.String(), v) {
			t.Fatal("the gateway log carries a value")
		}
	}
}
