package main

import (
	"context"
	"crypto/hkdf"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	ct "github.com/futureagi/agentcc-gateway/internal/connectortriggers"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func testRedisClientForTriggers(t *testing.T) (*redisstate.Client, string) {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset: a synthetic Redis is required")
	}
	prefix := fmt.Sprintf("test-trigger-cp-%s-%d:", strings.ReplaceAll(t.Name(), "/", "-"), time.Now().UTC().UnixNano())
	client, err := redisstate.NewClient(redisstate.Config{
		Address: addr,
		Timeout: 2 * time.Second,
	})
	if err != nil {
		t.Skipf("redis unavailable at %s: %v", addr, err)
	}
	rdb := client.Redis()
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		var cursor uint64
		pattern := "ctr:" + base64.RawURLEncoding.EncodeToString([]byte(prefix)) + ":*"
		for {
			keys, next, err := rdb.Scan(ctx, cursor, pattern, 200).Result()
			if err != nil {
				break
			}
			if len(keys) > 0 {
				_ = rdb.Del(ctx, keys...).Err()
			}
			cursor = next
			if cursor == 0 {
				break
			}
		}
		_ = client.Close()
	})
	return client, prefix
}

func waitServerReady(t *testing.T, baseURL string) {
	t.Helper()
	client := &http.Client{Timeout: time.Second}
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		resp, err := client.Get(baseURL + "/healthz")
		if err == nil {
			_ = resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				return
			}
		}
		time.Sleep(25 * time.Millisecond)
	}
	t.Fatalf("gateway did not become healthy at %s", baseURL)
}

func doHTTPRequest(t *testing.T, method, url, body string, headers map[string]string) (int, string) {
	t.Helper()
	var reader io.Reader
	if body != "" {
		reader = strings.NewReader(body)
	}
	req, err := http.NewRequest(method, url, reader)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := (&http.Client{Timeout: 5 * time.Second}).Do(req)
	if err != nil {
		t.Fatalf("%s %s failed: %v", method, url, err)
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("read response: %v", err)
	}
	return resp.StatusCode, string(raw)
}

func TestMainWiresProductionConnectorTriggerControlPlane(t *testing.T) {
	src, err := os.ReadFile("main.go")
	if err != nil {
		t.Fatalf("read main.go: %v", err)
	}
	s := string(src)
	for _, needle := range []string{
		"tenantStore:    tenantStore,",
		"runWiring(wiring, wiringOrder)",
		"configureConnectorTriggerControlPlane(wiring)",
		"wiring.startServerWiring()",
	} {
		if !strings.Contains(s, needle) {
			t.Fatalf("main.go missing %q", needle)
		}
	}
	if strings.Index(s, "runWiring(wiring, wiringOrder)") > strings.Index(s, "configureConnectorTriggerControlPlane(wiring)") ||
		strings.Index(s, "configureConnectorTriggerControlPlane(wiring)") > strings.Index(s, "wiring.startServerWiring()") {
		t.Fatal("configureConnectorTriggerControlPlane must run after runWiring and before startServerWiring")
	}
}

func TestConfigureConnectorTriggerControlPlaneFailsSafelyWhenDisabledOrUnconfigured(t *testing.T) {
	redisClient, prefix := testRedisClientForTriggers(t)
	tenants := tenant.NewStore()
	validKey := strings.Repeat("k", 32)

	// 1. Default config (MCP disabled, triggers unconfigured) -> leaves nil cleanly.
	cfgDisabled := config.DefaultConfig()
	cfgDisabled.MCP.StateKeys = []string{validKey}
	cfgDisabled.Redis.Prefix = prefix
	dDisabled := &wiringDeps{cfg: cfgDisabled, redis: redisClient, tenantStore: tenants}
	if err := configureConnectorTriggerControlPlane(dDisabled); err != nil {
		t.Fatalf("disabled config returned error: %v", err)
	}
	if dDisabled.triggerControlPlane != nil {
		t.Fatal("disabled config wired triggerControlPlane")
	}

	// 2. Enabled without StateKeys or without Redis or without tenantStore -> leaves nil safely.
	cfgNoKeys := config.DefaultConfig()
	cfgNoKeys.MCP.Enabled = true
	dNoKeys := &wiringDeps{cfg: cfgNoKeys, redis: redisClient, tenantStore: tenants}
	if err := configureConnectorTriggerControlPlane(dNoKeys); err != nil || dNoKeys.triggerControlPlane != nil {
		t.Fatalf("missing StateKeys: cp=%v err=%v", dNoKeys.triggerControlPlane, err)
	}

	cfgNoRedis := config.DefaultConfig()
	cfgNoRedis.MCP.Enabled = true
	cfgNoRedis.MCP.StateKeys = []string{validKey}
	dNoRedis := &wiringDeps{cfg: cfgNoRedis, tenantStore: tenants}
	if err := configureConnectorTriggerControlPlane(dNoRedis); err != nil || dNoRedis.triggerControlPlane != nil {
		t.Fatalf("missing Redis: cp=%v err=%v", dNoRedis.triggerControlPlane, err)
	}

	// 3. Invalid short StateKey when enabled -> fails closed with error.
	cfgShortKey := config.DefaultConfig()
	cfgShortKey.MCP.Enabled = true
	cfgShortKey.MCP.StateKeys = []string{"too-short"}
	dShortKey := &wiringDeps{cfg: cfgShortKey, redis: redisClient, tenantStore: tenants}
	if err := configureConnectorTriggerControlPlane(dShortKey); err == nil {
		t.Fatal("short StateKey unexpectedly succeeded")
	}

	// 4. Already-injected triggerControlPlane is preserved.
	injected := &triggerWiringControl{}
	cfgEnabled := config.DefaultConfig()
	cfgEnabled.MCP.Enabled = true
	cfgEnabled.MCP.StateKeys = []string{validKey}
	dInjected := &wiringDeps{cfg: cfgEnabled, redis: redisClient, tenantStore: tenants, triggerControlPlane: injected}
	if err := configureConnectorTriggerControlPlane(dInjected); err != nil {
		t.Fatalf("injected control plane error: %v", err)
	}
	if dInjected.triggerControlPlane != injected {
		t.Fatal("already-injected triggerControlPlane was overwritten")
	}
}

// loadTenants does the first load from a control plane that has no organization yet.
func loadTenants(t *testing.T, tenants *tenant.Store) {
	t.Helper()
	controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"status":true,"result":{}}`))
	}))
	defer controlPlane.Close()
	if err := tenant.SyncFromControlPlane(context.Background(), controlPlane.URL, "token", tenants); err != nil {
		t.Fatal(err)
	}
}

// With a control plane, no trigger work begins before its settings are loaded.
func TestConnectorTriggerWorkWaitsForTheControlPlane(t *testing.T) {
	redisClient, prefix := testRedisClientForTriggers(t)
	for _, url := range []string{"", "http://control-plane.invalid"} {
		cfg := config.DefaultConfig()
		cfg.MCP.Enabled = true
		cfg.MCP.StateKeys = []string{strings.Repeat("k", 32)}
		cfg.Redis.Prefix = prefix
		cfg.ControlPlane.URL = url
		d := &wiringDeps{cfg: cfg, redis: redisClient, tenantStore: tenant.NewStore()}
		if err := configureConnectorTriggerControlPlane(d); err != nil {
			t.Fatal(err)
		}
		if _, err := d.triggerControlPlane.Organizations(context.Background()); (err != nil) != (url != "") {
			t.Errorf("control plane %q: %v", url, err)
		}
		loadTenants(t, d.tenantStore)
		if _, err := d.triggerControlPlane.Organizations(context.Background()); err != nil {
			t.Errorf("control plane %q, after the load: %v", url, err)
		}
	}
}

type captureTriggerSender struct {
	mu          sync.Mutex
	destination string
	subID       string
	deliveryID  string
	body        []byte
	key         []byte
	calls       int
}

func (s *captureTriggerSender) Send(_ context.Context, destination, subscription, delivery string, body, key []byte, _ time.Time) ct.AttemptResult {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.calls++
	s.destination = destination
	s.subID = subscription
	s.deliveryID = delivery
	s.body = append([]byte(nil), body...)
	s.key = append([]byte(nil), key...)
	return ct.AttemptResult{Delivered: true, RunID: "run-e2e-1"}
}

func TestProductionConnectorTriggerControlPlaneEndToEndRedis(t *testing.T) {
	redisClient, prefix := testRedisClientForTriggers(t)
	tenants := tenant.NewStore()
	loadTenants(t, tenants)
	enabled := true
	if err := tenants.Set("org-a", &tenant.OrgConfig{
		MCP: &tenant.MCPOrgConfig{
			Enabled: true,
			Servers: map[string]*tenant.MCPServerOrgConfig{
				"gh": {
					URL:        "https://api.githubcopilot.com/mcp/",
					CatalogRef: "github/remote-pat@1.2.0",
					Enabled:    &enabled,
					Credential: &tenant.MCPServerCredential{
						Mode:         "shared",
						CredentialID: "cred-gh-e2e",
						State:        "active",
						Revision:     1,
					},
				},
				"gh-personal": {
					URL:        "https://api.githubcopilot.com/mcp/",
					CatalogRef: "github/remote-pat@1.2.0",
					Enabled:    &enabled,
					Credential: &tenant.MCPServerCredential{
						Mode:  "per_user",
						State: "active",
					},
				},
				"gmail-1": {
					URL:        "https://gmail.googleapis.com/mcp",
					CatalogRef: "gmail/futureagi-rest@2.0.0",
					Enabled:    &enabled,
					Credential: &tenant.MCPServerCredential{
						Mode:         "shared",
						Kind:         "oauth",
						CredentialID: "42",
						State:        "active",
					},
				},
			},
		},
	}); err != nil {
		t.Fatal(err)
	}

	adminToken := "prod-wiring-admin-token-0123456789"
	trigAdminToken := "prod-wiring-trigger-admin-token-9876543210"
	trigSum := sha256.Sum256([]byte(trigAdminToken))
	stateKey := strings.Repeat("z", 32)
	port := freePort(t)
	cfg := config.DefaultConfig()
	cfg.Server.Host = "127.0.0.1"
	cfg.Server.Port = port
	cfg.Admin.Token = adminToken
	cfg.Admin.TriggerAdminTokenSHA256 = hex.EncodeToString(trigSum[:])
	cfg.ControlPlane.URL = "https://control-plane.example.com"
	cfg.ControlPlane.AdminToken = adminToken
	cfg.MCP.Enabled = true
	cfg.MCP.StateKeys = []string{stateKey}
	cfg.Redis.Prefix = prefix

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	engine := pipeline.NewEngine()
	var mdb atomic.Pointer[modeldb.ModelDB]
	srv := server.New(cfg, "", registry, engine, nil, nil, nil, nil, &mdb, tenants, nil)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	wiring := &wiringDeps{
		cfg:         cfg,
		registry:    registry,
		redis:       redisClient,
		stateRedis:  redisClient,
		tenantStore: tenants,
	}
	if err := runWiring(wiring, []wiringStep{
		{"connectors", initConnectors},
		{"connector_triggers", initConnectorTriggers},
	}); err != nil {
		t.Fatalf("runWiring failed: %v", err)
	}
	if err := configureConnectorTriggerControlPlane(wiring); err != nil {
		t.Fatalf("configureConnectorTriggerControlPlane failed: %v", err)
	}
	cp, ok := wiring.triggerControlPlane.(*ct.ControlPlane)
	if !ok || cp == nil {
		t.Fatalf("triggerControlPlane = %T (%v), want non-nil *connectortriggers.ControlPlane", wiring.triggerControlPlane, wiring.triggerControlPlane)
	}

	wiring.engine, wiring.server, wiring.handlers, wiring.ctx = engine, srv, srv.Handlers(), ctx
	if err := wiring.startServerWiring(); err != nil {
		t.Fatalf("startServerWiring failed: %v", err)
	}
	// Cancel background worker immediately so explicit Worker.Step drives deterministic assertions below.
	cancel()

	served := make(chan error, 1)
	go func() { served <- srv.Start() }()
	t.Cleanup(func() {
		shutdownCtx, shutdownCancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer shutdownCancel()
		_ = srv.Shutdown(shutdownCtx)
		<-served
	})

	baseURL := fmt.Sprintf("http://127.0.0.1:%d", port)
	waitServerReady(t, baseURL)

	svc := srv.ConnectorTriggers()
	if svc == nil || svc.Codec == nil || svc.Resolver == nil {
		t.Fatalf("server connector trigger service incomplete: %+v", svc)
	}

	// 1. Discovery route accepts dedicated trigger-admin token for org-a, refuses org-b.
	code, body := doHTTPRequest(t, http.MethodGet, baseURL+"/-/orgs/org-a/connectors/gh/trigger-events", "", map[string]string{
		"Authorization": "Bearer " + trigAdminToken,
	})
	if code != http.StatusOK || !strings.Contains(body, `"push"`) {
		t.Fatalf("GET trigger-events = %d %s, want 200 containing push", code, body)
	}

	code, _ = doHTTPRequest(t, http.MethodGet, baseURL+"/-/orgs/org-b/connectors/gh/trigger-events", "", map[string]string{
		"Authorization": "Bearer " + adminToken,
	})
	if code != http.StatusNotFound {
		t.Fatalf("GET trigger-events for unknown org-b = %d, want 404", code)
	}

	// The list of all apps names the org's own connections, not the personal one, and is refused for org-b too.
	code, body = doHTTPRequest(t, http.MethodGet, baseURL+"/-/orgs/org-a/connectors/-/trigger-events", "", map[string]string{
		"Authorization": "Bearer " + trigAdminToken,
	})
	if code != http.StatusOK || !strings.Contains(body, `"connectorId":"gh","title":"GitHub"`) || strings.Contains(body, "gh-personal") {
		t.Fatalf("GET trigger-events of all apps = %d %s", code, body)
	}
	code, body = doHTTPRequest(t, http.MethodGet, baseURL+"/-/orgs/org-b/connectors/-/trigger-events", "", map[string]string{
		"Authorization": "Bearer " + adminToken,
	})
	if code != http.StatusNotFound || !strings.Contains(body, "trigger_not_found") {
		t.Fatalf("GET trigger-events of all apps for unknown org-b = %d %s", code, body)
	}

	// 2. Personal connector refused with spoofed X-User-Id, accepted with signed actor token.
	code, body = doHTTPRequest(t, http.MethodPost, baseURL+"/-/orgs/org-a/agents/agent-a/triggers", `{"connectorId":"gh-personal","event":"push"}`, map[string]string{
		"Authorization": "Bearer " + adminToken,
		"X-User-Id":     "spoofed-victim",
	})
	if code != http.StatusNotFound {
		t.Fatalf("personal trigger create with spoofed header = %d %s, want 404", code, body)
	}

	actorTok, err := cp.MintActorToken("org-a", "agent-a", "alice", time.Now().UTC().Add(5*time.Minute))
	if err != nil {
		t.Fatal(err)
	}
	code, body = doHTTPRequest(t, http.MethodPost, baseURL+"/-/orgs/org-a/agents/agent-a/triggers", `{"connectorId":"gh-personal","event":"push"}`, map[string]string{
		"Authorization":            "Bearer " + adminToken,
		ct.TriggerActorTokenHeader: actorTok,
	})
	if code != http.StatusCreated {
		t.Fatalf("personal trigger create with signed actor token = %d %s, want 201", code, body)
	}

	// 3. Shared GitHub webhook trigger creation via HTTP admin route.
	code, body = doHTTPRequest(t, http.MethodPost, baseURL+"/-/orgs/org-a/agents/agent-a/triggers", `{"connectorId":"gh","event":"push"}`, map[string]string{
		"Authorization": "Bearer " + adminToken,
	})
	if code != http.StatusCreated {
		t.Fatalf("POST triggers = %d %s, want 201", code, body)
	}
	var created ct.Subscription
	if err := json.Unmarshal([]byte(body), &created); err != nil {
		t.Fatalf("decode subscription: %v", err)
	}

	// Look up the bound endpoint from durable Redis state.
	snap, err := svc.Snapshot(context.Background(), "org-a")
	if err != nil {
		t.Fatalf("Snapshot failed: %v", err)
	}
	subRec, ok := snap.Subscriptions[created.ID]
	if !ok {
		t.Fatalf("subscription %q not found in Redis snapshot", created.ID)
	}
	ep := subRec.Binding.Endpoint
	vendorKey, err := cp.VendorVerificationKey(ep)
	if err != nil {
		t.Fatalf("VendorVerificationKey failed: %v", err)
	}

	// 4. Signed webhook POST to /v1/connectors/triggers/{endpointId} succeeds (202); bad signature fails (401).
	webhookBody := `{"ref":"refs/heads/main","after":"abc123"}`
	mac := hmac.New(sha256.New, vendorKey)
	_, _ = mac.Write([]byte(webhookBody))
	sig := "sha256=" + hex.EncodeToString(mac.Sum(nil))

	code, body = doHTTPRequest(t, http.MethodPost, baseURL+"/v1/connectors/triggers/"+ep.ID, webhookBody, map[string]string{
		"Content-Type":        "application/json",
		"X-Hub-Signature-256": "sha256=" + strings.Repeat("0", 64),
		"X-GitHub-Delivery":   "gh-deliv-1",
		"X-GitHub-Event":      "push",
	})
	if code != http.StatusUnauthorized {
		t.Fatalf("webhook bad signature = %d %s, want 401", code, body)
	}

	code, body = doHTTPRequest(t, http.MethodPost, baseURL+"/v1/connectors/triggers/"+ep.ID, webhookBody, map[string]string{
		"Content-Type":        "application/json",
		"X-Hub-Signature-256": sig,
		"X-GitHub-Delivery":   "gh-deliv-1",
		"X-GitHub-Event":      "push",
	})
	if code != http.StatusAccepted {
		t.Fatalf("webhook valid signature = %d %s, want 202", code, body)
	}

	// 5. Worker delivers the queued Redis job using ControlPlane.SigningKey and records delivered receipt.
	sender := &captureTriggerSender{}
	worker := &ct.Worker{Service: svc, Keys: cp, Sender: sender}
	progressed, err := worker.Step(context.Background(), "org-a")
	if err != nil || !progressed {
		t.Fatalf("worker.Step = (%v, %v), want (true, nil)", progressed, err)
	}
	if sender.calls != 1 || sender.subID != created.ID || len(sender.key) != 32 {
		t.Fatalf("unexpected delivery call: calls=%d sub=%q keyLen=%d", sender.calls, sender.subID, len(sender.key))
	}
	if sender.destination != "https://control-plane.example.com/agentcc/internal/connector-triggers/deliveries/org-a/agent-a" {
		t.Fatalf("unexpected delivery destination: %q", sender.destination)
	}

	// Deliveries route shows the delivered receipt.
	code, body = doHTTPRequest(t, http.MethodGet, baseURL+"/-/orgs/org-a/agents/agent-a/triggers/"+created.ID+"/deliveries", "", map[string]string{
		"Authorization": "Bearer " + adminToken,
	})
	if code != http.StatusOK || !strings.Contains(body, `"delivered"`) || !strings.Contains(body, `"run-e2e-1"`) {
		t.Fatalf("GET deliveries = %d %s, want 200 with delivered receipt", code, body)
	}

	// 6. Gmail poll subscription binds cleanly with PR #13050-compatible endpoint ID & key epoch.
	code, body = doHTTPRequest(t, http.MethodPost, baseURL+"/-/orgs/org-a/agents/agent-a/triggers", `{"connectorId":"gmail-1","event":"new_email"}`, map[string]string{
		"Authorization": "Bearer " + adminToken,
	})
	if code != http.StatusCreated {
		t.Fatalf("POST gmail trigger = %d %s, want 201", code, body)
	}
	var gmailSub ct.Subscription
	if err := json.Unmarshal([]byte(body), &gmailSub); err != nil {
		t.Fatal(err)
	}
	snap2, err := svc.Snapshot(context.Background(), "org-a")
	if err != nil {
		t.Fatal(err)
	}
	if got := snap2.Subscriptions[gmailSub.ID].Binding.Endpoint; got.ID != "poll-gmail-42" || got.KeyEpoch != "cred-42" || got.Account != "42" {
		t.Fatalf("gmail poll binding endpoint = %+v, want poll-gmail-42 / cred-42 / 42", got)
	}

	// 7. Enqueue a second webhook event, then revoke credential before delivery:
	// new webhooks must return 404, Organizations must still include org-a, and
	// Worker.Step must reject the queued job as binding_revoked without calling sender.
	webhookBody2 := `{"ref":"refs/heads/main","after":"def456"}`
	mac2 := hmac.New(sha256.New, vendorKey)
	_, _ = mac2.Write([]byte(webhookBody2))
	sig2 := "sha256=" + hex.EncodeToString(mac2.Sum(nil))
	code, body = doHTTPRequest(t, http.MethodPost, baseURL+"/v1/connectors/triggers/"+ep.ID, webhookBody2, map[string]string{
		"Content-Type":        "application/json",
		"X-Hub-Signature-256": sig2,
		"X-GitHub-Delivery":   "gh-deliv-before-revoke",
		"X-GitHub-Event":      "push",
	})
	if code != http.StatusAccepted {
		t.Fatalf("second webhook before revocation = %d %s, want 202", code, body)
	}
	if err := tenants.Set("org-a", &tenant.OrgConfig{
		MCP: &tenant.MCPOrgConfig{
			Enabled: true,
			Servers: map[string]*tenant.MCPServerOrgConfig{
				"gh": {
					URL:        "https://api.githubcopilot.com/mcp/",
					CatalogRef: "github/remote-pat@1.2.0",
					Enabled:    &enabled,
					Credential: &tenant.MCPServerCredential{
						Mode:         "shared",
						CredentialID: "cred-gh-e2e",
						State:        "revoked",
						Revision:     1,
					},
				},
			},
		},
	}); err != nil {
		t.Fatal(err)
	}
	code, body = doHTTPRequest(t, http.MethodPost, baseURL+"/v1/connectors/triggers/"+ep.ID, webhookBody, map[string]string{
		"Content-Type":        "application/json",
		"X-Hub-Signature-256": sig,
		"X-GitHub-Delivery":   "gh-deliv-2",
		"X-GitHub-Event":      "push",
	})
	if code != http.StatusNotFound {
		t.Fatalf("webhook after credential revocation = %d %s, want 404", code, body)
	}
	orgs, err := cp.Organizations(context.Background())
	if err != nil || len(orgs) == 0 || orgs[0] != "org-a" {
		t.Fatalf("Organizations after revocation = (%v, %v), want org-a included", orgs, err)
	}
	progressed, err = worker.Step(context.Background(), "org-a")
	if err != nil || !progressed {
		t.Fatalf("worker.Step after revocation = (%v, %v), want (true, nil)", progressed, err)
	}
	if sender.calls != 1 {
		t.Fatalf("sender was called after revocation: calls=%d, want 1", sender.calls)
	}
	snapAfterRevoke, err := svc.Snapshot(context.Background(), "org-a")
	if err != nil {
		t.Fatal(err)
	}
	receipts := snapAfterRevoke.Receipts[created.ID]
	foundRejected := false
	for _, r := range receipts {
		if r.Status == "rejected" && r.Error == "binding_unavailable" {
			foundRejected = true
		}
	}
	if !foundRejected {
		t.Fatalf("revoked queued job did not record rejected/binding_unavailable receipt: %+v", receipts)
	}
}

func TestProductionWiringPerUserGmailPollTargetToInternalDelivery(t *testing.T) {
	redisClient, prefix := testRedisClientForTriggers(t)
	tenants := tenant.NewStore()
	loadTenants(t, tenants)
	enabled := true
	if err := tenants.Set("org-gmail", &tenant.OrgConfig{
		MCP: &tenant.MCPOrgConfig{
			Enabled: true,
			Servers: map[string]*tenant.MCPServerOrgConfig{
				"gmail-personal": {
					URL:        "https://gmail.googleapis.com/mcp",
					CatalogRef: "gmail/futureagi-rest@2.0.0",
					Enabled:    &enabled,
					Credential: &tenant.MCPServerCredential{
						Mode:  "per_user",
						State: "active",
					},
				},
			},
		},
	}); err != nil {
		t.Fatal(err)
	}

	const (
		adminToken    = "synthetic-admin-token-per-user-gmail-0123456789"
		stateKey      = "synthetic-persistent-state-key-per-user-gmail-32b"
		channelSecret = "synthetic-django-channel-secret-per-user-gmail-32"
	)

	// Mock Django internal endpoints: poll-targets + upstream-token.
	var pollTargetsCalls atomic.Int32
	var tokenCalls atomic.Int32
	djangoSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Agentcc-MCP-Internal") != channelSecret {
			http.Error(w, `{"error":"unauthorized"}`, http.StatusUnauthorized)
			return
		}
		switch r.URL.Path {
		case ct.PollTargetsPath:
			pollTargetsCalls.Add(1)
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"targets":[{"org_id":"org-gmail","account":"user:77","connector_id":"gmail-personal","provider_id":"gmail","endpoint_id":"poll-gmail-user:77","key_epoch":"user-77","event":"new_email","delivery":"poll","cursor_key":"poll-gmail-501","poll_interval_seconds":10,"metadata":{"server_id":"gmail-personal","scope":"user","user_id":"77"}}]}`))
		case ct.UpstreamTokenPath:
			tokenCalls.Add(1)
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"access_token":"synthetic-gmail-oauth-access","token_type":"Bearer","expires_at":"2030-01-01T00:00:00Z","credential_version":1}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer djangoSrv.Close()

	// Mock Gmail API: getProfile (seed) + history.list (messageAdded).
	gmailSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer synthetic-gmail-oauth-access" {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/gmail/v1/users/me/profile":
			_, _ = w.Write([]byte(`{"emailAddress":"user77@example.test","historyId":"2000"}`))
		case "/gmail/v1/users/me/history":
			_, _ = w.Write([]byte(`{"historyId":"2001","history":[{"id":"2001","messagesAdded":[{"message":{"id":"msg-7701","threadId":"thr-7701","labelIds":["INBOX"]}}]}]}`))
		case "/gmail/v1/users/me/messages/msg-7701":
			_, _ = w.Write([]byte(`{"id":"msg-7701","threadId":"thr-7701","historyId":"2001","labelIds":["INBOX"],"snippet":"Hello personal inbox","internalDate":"1797710400000","payload":{"headers":[{"name":"From","value":"sender@example.test"},{"name":"Subject","value":"Per-user Gmail trigger"}]}}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer gmailSrv.Close()

	cfg := config.DefaultConfig()
	cfg.MCP.Enabled = true
	cfg.MCP.StateKeys = []string{stateKey}
	cfg.MCP.Django.BaseURL = djangoSrv.URL
	cfg.MCP.Django.InternalTokenSecret = channelSecret
	cfg.ControlPlane.URL = "https://control-plane.example.com"
	port := freePort(t)
	cfg.Server.Host = "127.0.0.1"
	cfg.Server.Port = port
	cfg.Admin.Token = adminToken
	cfg.Redis.Prefix = prefix

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	engine := pipeline.NewEngine()
	var mdb atomic.Pointer[modeldb.ModelDB]
	srv := server.New(cfg, "", registry, engine, nil, nil, nil, nil, &mdb, tenants, nil)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	deps := &wiringDeps{
		cfg:         cfg,
		registry:    registry,
		redis:       redisClient,
		stateRedis:  redisClient,
		tenantStore: tenants,
	}
	if err := runWiring(deps, []wiringStep{
		{"connectors", initConnectors},
		{"connector_triggers", initConnectorTriggers},
	}); err != nil {
		t.Fatalf("runWiring failed: %v", err)
	}
	if err := configureConnectorTriggerControlPlane(deps); err != nil {
		t.Fatalf("configureConnectorTriggerControlPlane failed: %v", err)
	}
	cp, ok := deps.triggerControlPlane.(*ct.ControlPlane)
	if !ok || cp == nil {
		t.Fatalf("triggerControlPlane = %T, want *ct.ControlPlane", deps.triggerControlPlane)
	}

	deps.engine, deps.server, deps.handlers, deps.ctx = engine, srv, srv.Handlers(), ctx
	if err := deps.startServerWiring(); err != nil {
		t.Fatalf("startServerWiring failed: %v", err)
	}
	// Cancel background worker/poller immediately so explicit PollOnce + Worker.Step drive deterministic assertions.
	cancel()

	served := make(chan error, 1)
	go func() { served <- srv.Start() }()
	t.Cleanup(func() {
		shutdownCtx, shutdownCancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer shutdownCancel()
		_ = srv.Shutdown(shutdownCtx)
		<-served
	})
	baseURL := fmt.Sprintf("http://127.0.0.1:%d", port)
	waitServerReady(t, baseURL)
	svc := srv.ConnectorTriggers()
	if svc == nil || svc.Codec == nil || svc.Resolver == nil {
		t.Fatalf("server connector trigger service incomplete: %+v", svc)
	}
	testCtx := context.Background()

	// 1. Create per-user Gmail trigger subscription via real admin HTTP endpoint with signed actor token.
	actorTok, err := cp.MintActorToken("org-gmail", "agent-mail", "77", time.Now().UTC().Add(time.Hour))
	if err != nil {
		t.Fatalf("MintActorToken failed: %v", err)
	}
	code, body := doHTTPRequest(t, http.MethodPost, baseURL+"/-/orgs/org-gmail/agents/agent-mail/triggers", `{"connectorId":"gmail-personal","event":"new_email"}`, map[string]string{
		"Authorization":            "Bearer " + adminToken,
		ct.TriggerActorTokenHeader: actorTok,
	})
	if code != http.StatusCreated {
		t.Fatalf("POST per-user gmail trigger = %d %s, want 201", code, body)
	}
	var created ct.Subscription
	if err := json.Unmarshal([]byte(body), &created); err != nil {
		t.Fatal(err)
	}

	// 2. Fetch poll targets through real HTTPPollControlPlane -> Poller -> GmailPollAdapter -> Service.Accept.
	pollCP, err := ct.NewHTTPPollControlPlane(ct.HTTPPollControlPlaneOptions{
		BaseURL:     djangoSrv.URL,
		Secret:      channelSecret,
		AdminTokens: []string{adminToken},
	})
	if err != nil {
		t.Fatalf("NewHTTPPollControlPlane failed: %v", err)
	}
	// The background poller may have sent one before its cancel.
	pollTargetsBefore := pollTargetsCalls.Load()
	targets, err := pollCP.PollTargets(testCtx)
	if err != nil || len(targets) != 1 {
		t.Fatalf("PollTargets = (%d, %v), want 1 target", len(targets), err)
	}

	gmailAdapter := ct.NewGmailPollAdapter(pollCP)
	gmailAdapter.BaseURL = gmailSrv.URL
	gmailAdapter.Client = gmailSrv.Client()
	now := time.Now().UTC()
	poller := &ct.Poller{
		Service: svc,
		Targets: pollCP,
		Adapters: map[string]ct.PollAdapter{
			"gmail/new_email": gmailAdapter,
		},
		Now: func() time.Time { return now },
	}
	seedRes, err := poller.PollOnce(testCtx, targets[0])
	if err != nil || seedRes.SkippedUnbound || !seedRes.Seeded {
		t.Fatalf("seed PollOnce = (%+v, %v), want seeded and bound", seedRes, err)
	}
	poller.Now = func() time.Time { return now.Add(30 * time.Second) }
	pollRes, err := poller.PollOnce(testCtx, targets[0])
	if err != nil || pollRes.SkippedUnbound || pollRes.Accepted != 1 {
		t.Fatalf("event PollOnce = (%+v, %v), want Accepted=1 and bound", pollRes, err)
	}

	// 3. Worker delivers using ControlPlane.SigningKey derived from channelSecret; verify exact receiver HKDF+HMAC!
	var deliveredDest, deliveredSub, deliveredID string
	var deliveredBody []byte
	verifyingSender := deliverySenderFunc(func(_ context.Context, dest, subID, delivID string, payload, key []byte, ts time.Time) ct.AttemptResult {
		deliveredDest, deliveredSub, deliveredID = dest, subID, delivID
		deliveredBody = append([]byte(nil), payload...)
		if dest != "https://control-plane.example.com/agentcc/internal/connector-triggers/deliveries/org-gmail/agent-mail" {
			return ct.AttemptResult{Code: "wrong_destination"}
		}
		// Independently derive key from channelSecret matching Django connector_trigger_deliveries.py.
		master, err := hkdf.Key(sha256.New, []byte(channelSecret), []byte("agentcc-connector-trigger-delivery-key"), "agentcc-connector-trigger-delivery-key/v1", 32)
		if err != nil {
			return ct.AttemptResult{Code: "hkdf_err"}
		}
		var info []byte
		for _, p := range []string{"org-gmail", "agent-mail", "trig-" + subID} {
			info = binary.BigEndian.AppendUint32(info, uint32(len(p)))
			info = append(info, p...)
		}
		wantKey, err := hkdf.Key(sha256.New, master, []byte("agentcc-connector-trigger-delivery-key"), string(info), 32)
		if err != nil || !hmac.Equal(key, wantKey) {
			return ct.AttemptResult{Code: "key_mismatch"}
		}
		return ct.AttemptResult{Delivered: true, RunID: "trig-prod-wiring-7701"}
	})

	worker := &ct.Worker{Service: svc, Keys: cp, Sender: verifyingSender}
	progressed, err := worker.Step(testCtx, "org-gmail")
	if err != nil || !progressed {
		t.Fatalf("worker.Step = (%v, %v), want (true, nil)", progressed, err)
	}
	if deliveredSub != created.ID || deliveredID == "" || !strings.Contains(string(deliveredBody), `"msg-7701"`) {
		t.Fatalf("unexpected delivery: dest=%q sub=%q id=%q body=%s", deliveredDest, deliveredSub, deliveredID, deliveredBody)
	}

	// 4. Delivery receipt endpoint reports delivered with runId from receiver.
	code, body = doHTTPRequest(t, http.MethodGet, baseURL+"/-/orgs/org-gmail/agents/agent-mail/triggers/"+created.ID+"/deliveries", "", map[string]string{
		"Authorization":            "Bearer " + adminToken,
		ct.TriggerActorTokenHeader: actorTok,
	})
	if code != http.StatusOK || !strings.Contains(body, `"delivered"`) || !strings.Contains(body, `"trig-prod-wiring-7701"`) {
		t.Fatalf("GET deliveries = %d %s, want 200 with delivered receipt & runId", code, body)
	}
	if polled := pollTargetsCalls.Load() - pollTargetsBefore; polled != 1 || tokenCalls.Load() < 2 {
		t.Fatalf("unexpected internal control plane calls: pollTargets=%d token=%d", polled, tokenCalls.Load())
	}
}

type deliverySenderFunc func(context.Context, string, string, string, []byte, []byte, time.Time) ct.AttemptResult

func (f deliverySenderFunc) Send(ctx context.Context, dest, sub, deliv string, body, key []byte, now time.Time) ct.AttemptResult {
	return f(ctx, dest, sub, deliv, body, key, now)
}
