package main

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	ct "github.com/futureagi/agentcc-gateway/internal/connectortriggers"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func hexMAC(key, message string) string {
	mac := hmac.New(sha256.New, []byte(key))
	_, _ = mac.Write([]byte(message))
	return hex.EncodeToString(mac.Sum(nil))
}

// A person sets a webhook up through the running gateway with its real Redis
// and shipped catalog, and the vendor's signed request then reaches it.
func TestWebhookSetupThroughTheRunningGateway(t *testing.T) {
	redisClient, prefix := testRedisClientForTriggers(t)
	tenants := tenant.NewStore()
	loadTenants(t, tenants)
	connect := func(org, state string) {
		t.Helper()
		servers := map[string]*tenant.MCPServerOrgConfig{}
		for id, ref := range map[string]string{"github": "github/remote-pat", "stripe": "stripe/agent-key", "slack": "slack/mcp"} {
			servers[id] = &tenant.MCPServerOrgConfig{URL: "https://" + id + ".example.com/mcp", CatalogRef: ref, Credential: &tenant.MCPServerCredential{Mode: "shared", CredentialID: "cred-" + org + "-" + id, State: state, Revision: 1}}
		}
		servers["github-own"] = &tenant.MCPServerOrgConfig{URL: "https://github.example.com/mcp", CatalogRef: "github/remote-pat", Credential: &tenant.MCPServerCredential{Mode: "per_user", State: "active"}}
		if err := tenants.Set(org, &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{Enabled: true, Servers: servers}}); err != nil {
			t.Fatal(err)
		}
	}
	connect("org-a", "active")
	connect("org-b", "active")

	const adminToken, channel = "synthetic-admin-token-webhook-setup", "synthetic-channel-secret-webhook-setup-32"
	port := freePort(t)
	baseURL := fmt.Sprintf("http://127.0.0.1:%d", port)
	cfg := config.DefaultConfig()
	cfg.Server.Host, cfg.Server.Port = "127.0.0.1", port
	cfg.Server.ConnectorTriggerPublicURL = baseURL
	cfg.Admin.Token = adminToken
	triggerSum := sha256.Sum256([]byte("synthetic-trigger-admin-token"))
	cfg.Admin.TriggerAdminTokenSHA256 = hex.EncodeToString(triggerSum[:])
	cfg.ControlPlane.URL, cfg.ControlPlane.AdminToken = "https://control-plane.example.com", adminToken
	cfg.MCP.Enabled = true
	cfg.MCP.StateKeys = []string{strings.Repeat("z", 32)}
	cfg.MCP.Django.InternalTokenSecret = channel
	cfg.Redis.Prefix = prefix
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	engine := pipeline.NewEngine()
	var mdb atomic.Pointer[modeldb.ModelDB]
	srv := server.New(cfg, "", registry, engine, nil, nil, nil, nil, &mdb, tenants, nil)
	ctx, cancel := context.WithCancel(context.Background())
	wiring := &wiringDeps{cfg: cfg, registry: registry, redis: redisClient, stateRedis: redisClient, tenantStore: tenants}
	if err := runWiring(wiring, []wiringStep{{"connectors", initConnectors}, {"connector_triggers", initConnectorTriggers}}); err != nil {
		t.Fatal(err)
	}
	if err := configureConnectorTriggerControlPlane(wiring); err != nil {
		t.Fatal(err)
	}
	wiring.engine, wiring.server, wiring.handlers, wiring.ctx = engine, srv, srv.Handlers(), ctx
	if err := wiring.startServerWiring(); err != nil {
		t.Fatal(err)
	}
	cancel()
	served := make(chan error, 1)
	go func() { served <- srv.Start() }()
	t.Cleanup(func() {
		stop, done := context.WithTimeout(context.Background(), 2*time.Second)
		defer done()
		_ = srv.Shutdown(stop)
		<-served
	})
	waitServerReady(t, baseURL)

	admin := map[string]string{"Authorization": "Bearer " + adminToken}
	call := func(want int, method, org, path, body string, headers map[string]string) string {
		t.Helper()
		code, answer := doHTTPRequest(t, method, baseURL+"/-/orgs/"+org+"/connectors/"+path, body, headers)
		if code != want {
			t.Fatalf("%s %s = %d %s, want %d", method, path, code, answer, want)
		}
		return answer
	}
	setup := func(org, connector string, headers map[string]string) ct.WebhookSetup {
		t.Helper()
		var out ct.WebhookSetup
		if err := json.Unmarshal([]byte(call(200, "GET", org, connector+"/webhook-setup", "", headers)), &out); err != nil {
			t.Fatal(err)
		}
		return out
	}
	secretOf := func(action, org, connector, event string, headers map[string]string) string {
		t.Helper()
		var out ct.WebhookSecret
		if err := json.Unmarshal([]byte(call(200, "POST", org, connector+"/webhook-setup/"+action, `{"event":"`+event+`"}`, headers)), &out); err != nil || out.Secret == "" {
			t.Fatal(err, "no secret")
		}
		return out.Secret
	}
	deliveries := 0
	post := func(want int, url, body string, headers map[string]string) string {
		t.Helper()
		code, answer := doHTTPRequest(t, "POST", url, body, headers)
		if code != want {
			t.Fatalf("delivery = %d %s, want %d", code, answer, want)
		}
		return answer
	}
	github := func(want int, url, secret string) {
		t.Helper()
		deliveries++
		body := fmt.Sprintf(`{"ref":"refs/heads/main","n":%d}`, deliveries)
		post(want, url, body, map[string]string{"Content-Type": "application/json", "X-GitHub-Event": "push", "X-GitHub-Delivery": fmt.Sprintf("d-%d", deliveries), "X-Hub-Signature-256": "sha256=" + hexMAC(secret, body)})
	}
	stripeSigned := func(secret, body string) map[string]string {
		at := fmt.Sprint(time.Now().Unix())
		return map[string]string{"Content-Type": "application/json", "Stripe-Signature": "t=" + at + ",v1=" + hexMAC(secret, at+"."+body)}
	}
	const checkout = "checkout.session.completed"
	stripeBody := func() string {
		deliveries++
		return fmt.Sprintf(`{"id":"evt_%d","type":%q,"created":%d}`, deliveries, checkout, time.Now().Unix())
	}
	stripe := func(want int, url, secret string) {
		t.Helper()
		body := stripeBody()
		post(want, url, body, stripeSigned(secret, body))
	}

	// Nobody without the admin token reads or changes anything. The token that
	// manages triggers lists the events, and does not reach a secret.
	triggerAdmin := map[string]string{"Authorization": "Bearer synthetic-trigger-admin-token"}
	call(200, "GET", "org-a", "github/trigger-events", "", triggerAdmin)
	for _, path := range []string{"", "/reveal", "/rotate", "/vendor-secret/clear"} {
		method := "POST"
		if path == "" {
			method = "GET"
		}
		for _, headers := range []map[string]string{nil, triggerAdmin} {
			call(401, method, "org-a", "github/webhook-setup"+path, `{"event":"push"}`, headers)
		}
	}
	call(401, "PUT", "org-a", "stripe/webhook-setup/vendor-secret", `{"event":"x","secret":"whsec_12345678"}`, nil)

	// 1. Our secret, as GitHub takes it.
	event := setup("org-a", "github", admin).Events[0]
	if event.Event != "push" || !strings.HasPrefix(event.WebhookURL, baseURL+ct.WebhookIngressPath) {
		t.Fatalf("setup = %+v", event)
	}
	secret := secretOf("reveal", "org-a", "github", "push", admin)
	github(202, event.WebhookURL, secret)
	github(401, event.WebhookURL, secret+"0")
	if h := setup("org-a", "github", admin).Events[0].Health; h.LastReceivedAt == nil {
		t.Errorf("health = %+v", h)
	}
	rotated := secretOf("rotate", "org-a", "github", "push", admin)
	github(202, event.WebhookURL, rotated)
	github(401, event.WebhookURL, secret)

	// 2. Stripe issues its own.
	const whsec = "whsec_test_12345"
	stripeURL, otherURL := setup("org-a", "stripe", admin).Events[0].WebhookURL, setup("org-b", "stripe", admin).Events[0].WebhookURL
	generated := secretOf("reveal", "org-a", "stripe", checkout, admin)
	secretOf("reveal", "org-b", "stripe", checkout, admin)
	stripe(202, stripeURL, generated)
	answer := call(200, "PUT", "org-a", "stripe/webhook-setup/vendor-secret", `{"event":"`+checkout+`","secret":"`+whsec+`"}`, admin)
	answer += call(200, "GET", "org-a", "stripe/webhook-setup", "", admin)
	if strings.Contains(answer, whsec) || !strings.Contains(answer, `"hasVendorSecret":true`) {
		t.Fatalf("answers = %s", answer)
	}
	stripe(202, stripeURL, whsec)
	stripe(401, stripeURL, generated)
	stripe(401, otherURL, whsec)
	body := stripeBody()
	post(401, stripeURL, strings.Replace(body, "evt_", "evt_9", 1), stripeSigned(whsec, body))
	call(409, "POST", "org-a", "stripe/webhook-setup/reveal", `{"event":"`+checkout+`"}`, admin)
	call(400, "PUT", "org-a", "stripe/webhook-setup/vendor-secret", `{"event":"`+checkout+`","secret":"short"}`, admin)
	// It is sealed where it is kept.
	rdb := redisClient.Redis()
	pattern := "ctr:" + base64.RawURLEncoding.EncodeToString([]byte(prefix)) + ":*:secrets"
	keys, err := rdb.Keys(context.Background(), pattern).Result()
	if err != nil || len(keys) != 2 {
		t.Fatal(keys, err)
	}
	for _, key := range keys {
		rows, err := rdb.HGetAll(context.Background(), key).Result()
		if err != nil || strings.Contains(fmt.Sprint(rows), whsec) {
			t.Fatal("secret in plaintext", err)
		}
	}
	call(200, "POST", "org-a", "stripe/webhook-setup/vendor-secret/clear", `{"event":"`+checkout+`"}`, admin)
	stripe(401, stripeURL, whsec)
	stripe(401, stripeURL, generated)

	// 3. Slack asks for its value back before it saves the address.
	slackEvent := setup("org-a", "slack", admin).Events[0]
	call(200, "PUT", "org-a", "slack/webhook-setup/vendor-secret", `{"event":"`+slackEvent.Event+`","secret":"slack-signing-secret"}`, admin)
	question, at := `{"type":"url_verification","challenge":"3eZbrw1aB","token":"t"}`, fmt.Sprint(time.Now().Unix())
	slack := func(key string) map[string]string {
		return map[string]string{"Content-Type": "application/json", "X-Slack-Request-Timestamp": at, "X-Slack-Signature": "v0=" + hexMAC(key, "v0:"+at+":"+question)}
	}
	if got := post(200, slackEvent.WebhookURL, question, slack("slack-signing-secret")); strings.TrimSpace(got) != `{"challenge":"3eZbrw1aB"}` {
		t.Errorf("challenge = %s", got)
	}
	post(401, slackEvent.WebhookURL, question, slack("another-signing-secret"))

	// 4. A person's own account needs a token that names the person, made with
	// the secret this gateway shares with the control plane.
	call(404, "GET", "org-a", "github-own/webhook-setup", "", admin)
	as := func(org, user string) map[string]string {
		token, err := ct.MintActorToken(channel, org, "", user, time.Now().Add(time.Minute))
		if err != nil {
			t.Fatal(err)
		}
		return map[string]string{"Authorization": "Bearer " + adminToken, ct.TriggerActorTokenHeader: token}
	}
	call(404, "GET", "org-a", "github-own/webhook-setup", "", as("org-b", "alice"))
	own := setup("org-a", "github-own", as("org-a", "alice")).Events[0].WebhookURL
	ownSecret := secretOf("reveal", "org-a", "github-own", "push", as("org-a", "alice"))
	github(202, own, ownSecret)
	purge := func(body string) {
		t.Helper()
		if code, answer := doHTTPRequest(t, "POST", baseURL+"/-/mcp/credentials/purge", body, admin); code != 200 {
			t.Fatalf("purge = %d %s", code, answer)
		}
	}
	purge(`{"org_id":"org-a","server_id":"github-own","user_id":"alice"}`)
	github(202, own, ownSecret)
	purge(`{"org_id":"org-a","server_id":"github-own","user_id":"alice","disconnected":true}`)
	github(404, own, ownSecret)

	// 5. Disconnecting the org's account ends its webhooks.
	github(202, event.WebhookURL, rotated)
	connect("org-a", "revoked")
	purge(`{"org_id":"org-a","server_id":"github"}`)
	github(404, event.WebhookURL, rotated)
	connect("org-a", "active")
	github(404, event.WebhookURL, rotated)

	// 6. Erasing the org leaves nothing of it.
	if _, err := srv.ConnectorTriggers().RemoveOrg(context.Background(), "org-a"); err != nil {
		t.Fatal(err)
	}
	stripe(404, stripeURL, whsec)
	if left, _ := rdb.Keys(context.Background(), pattern).Result(); len(left) != 1 {
		t.Errorf("records left: %v", left)
	}
}
