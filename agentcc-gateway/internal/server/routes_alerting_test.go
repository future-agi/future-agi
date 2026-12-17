package server

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const alertTestOrg = "org-alert-test"

// alertTestServer is a gateway whose tenant store holds one org with the
// given channels. allow is mcp.egress.private_allow.
func alertTestServer(t *testing.T, channels []*tenant.AlertChannelConfig, allow ...string) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Admin.Token = "alert-admin"
	cfg.MCP.Egress.PrivateAllow = allow
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	store := tenant.NewStore()
	store.Set(alertTestOrg, &tenant.OrgConfig{Alerting: &tenant.AlertingConfig{Channels: channels}})
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), store, nil)
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		srv.Shutdown(ctx)
	})
	return srv
}

func postChannelTest(t *testing.T, srv *Server, token, body string) (int, alertChannelTestResult, string) {
	t.Helper()
	req := httptest.NewRequest("POST", "/-/orgs/"+alertTestOrg+"/alerting/channels/test", strings.NewReader(body))
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	var result alertChannelTestResult
	_ = json.Unmarshal(w.Body.Bytes(), &result)
	return w.Code, result, w.Body.String()
}

// receiver records the requests a destination gets and answers with status.
type receiver struct {
	mu     sync.Mutex
	bodies []string
	header http.Header
}

func newReceiver(t *testing.T, status int, answer string) (*httptest.Server, *receiver) {
	t.Helper()
	rec := &receiver{}
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		rec.mu.Lock()
		rec.bodies = append(rec.bodies, string(body))
		rec.header = r.Header.Clone()
		rec.mu.Unlock()
		w.WriteHeader(status)
		_, _ = w.Write([]byte(answer))
	}))
	t.Cleanup(ts.Close)
	return ts, rec
}

func TestAlertChannelTestDeliversSampleAlertWithHeaders(t *testing.T) {
	ts, rec := newReceiver(t, http.StatusOK, "ok")
	srv := alertTestServer(t, []*tenant.AlertChannelConfig{{
		Name: "teams", Type: "webhook", URL: ts.URL + "/hook/secret-path-token",
		Headers: map[string]string{"X-Team-Token": "t0ken"},
	}}, "127.0.0.1/32")

	code, result, raw := postChannelTest(t, srv, "alert-admin", `{"channel":"teams"}`)
	if code != http.StatusOK || !result.Delivered || result.StatusCode != 200 || result.Refused || result.Error != "" {
		t.Fatalf("test send = %d %s; want delivered 200", code, raw)
	}
	if result.Channel != "teams" || result.Type != "webhook" {
		t.Fatalf("result names %q/%q", result.Channel, result.Type)
	}
	rec.mu.Lock()
	defer rec.mu.Unlock()
	if len(rec.bodies) != 1 {
		t.Fatalf("destination got %d requests, want 1", len(rec.bodies))
	}
	var alert map[string]any
	if err := json.Unmarshal([]byte(rec.bodies[0]), &alert); err != nil {
		t.Fatalf("payload is not JSON: %v", err)
	}
	if alert["test"] != true || alert["severity"] != "info" {
		t.Fatalf("payload %v is not marked as a test alert", alert)
	}
	if rec.header.Get("X-Team-Token") != "t0ken" {
		t.Fatalf("channel header not sent: %v", rec.header)
	}
}

func TestAlertChannelTestReportsDestinationError(t *testing.T) {
	ts, _ := newReceiver(t, http.StatusBadRequest, "Webhook message delivery failed with error: bad payload")
	srv := alertTestServer(t, []*tenant.AlertChannelConfig{{
		Name: "teams", Type: "webhook", URL: ts.URL + "/webhookb2/abcdefghijklmnopqrstuvwxyz0123456789",
	}}, "127.0.0.1/32")

	code, result, raw := postChannelTest(t, srv, "alert-admin", `{"channel":"teams"}`)
	if code != http.StatusOK || result.Delivered || result.StatusCode != 400 || result.Refused {
		t.Fatalf("test send = %d %s; want undelivered 400", code, raw)
	}
	if result.Error != "webhook returned 400" || !strings.Contains(result.ResponseBody, "bad payload") {
		t.Fatalf("error %q body %q do not say what the destination answered", result.Error, result.ResponseBody)
	}
	if strings.Contains(raw, "abcdefghijklmnopqrstuvwxyz") {
		t.Fatalf("answer leaks the channel URL: %s", raw)
	}
}

func TestAlertChannelTestReportsEgressRefusal(t *testing.T) {
	ts, rec := newReceiver(t, http.StatusOK, "ok")
	// No private_allow: the loopback receiver is refused, as it would be for
	// a real alert.
	srv := alertTestServer(t, []*tenant.AlertChannelConfig{{
		Name: "internal", Type: "slack", URL: ts.URL + "/services/T000/B000/secretsecretsecretsecret",
	}})

	code, result, raw := postChannelTest(t, srv, "alert-admin", `{"channel":"internal"}`)
	if code != http.StatusOK || result.Delivered || !result.Refused || result.StatusCode != 0 {
		t.Fatalf("test send = %d %s; want refused", code, raw)
	}
	if !strings.Contains(result.Error, "mcp.egress.private_allow") {
		t.Fatalf("refusal %q does not name the allowlist", result.Error)
	}
	if strings.Contains(raw, "secretsecret") || strings.Contains(raw, "127.0.0.1") {
		t.Fatalf("answer leaks the URL or address: %s", raw)
	}
	rec.mu.Lock()
	defer rec.mu.Unlock()
	if len(rec.bodies) != 0 {
		t.Fatalf("a refused destination was reached %d times", len(rec.bodies))
	}
}

func TestAlertChannelTestLogChannel(t *testing.T) {
	srv := alertTestServer(t, []*tenant.AlertChannelConfig{{Name: "log", Type: "log"}})
	code, result, raw := postChannelTest(t, srv, "alert-admin", `{"channel":"log"}`)
	if code != http.StatusOK || !result.Delivered || result.StatusCode != 0 {
		t.Fatalf("log channel test = %d %s; want delivered", code, raw)
	}
}

func TestAlertChannelTestRefusals(t *testing.T) {
	srv := alertTestServer(t, []*tenant.AlertChannelConfig{{Name: "log", Type: "log"}})
	for _, tc := range []struct {
		name, token, body string
		want              int
		wantInBody        string
	}{
		{"no admin token", "", `{"channel":"log"}`, http.StatusUnauthorized, "unauthorized"},
		{"wrong admin token", "nope", `{"channel":"log"}`, http.StatusUnauthorized, "unauthorized"},
		{"unknown channel", "alert-admin", `{"channel":"missing"}`, http.StatusNotFound, "channel_not_found"},
		{"empty channel", "alert-admin", `{"channel":"  "}`, http.StatusBadRequest, "missing_channel"},
		{"unknown field", "alert-admin", `{"channel":"log","url":"http://x"}`, http.StatusBadRequest, "invalid_request"},
	} {
		code, _, raw := postChannelTest(t, srv, tc.token, tc.body)
		if code != tc.want || !strings.Contains(raw, tc.wantInBody) {
			t.Errorf("%s: %d %s; want %d with %s", tc.name, code, raw, tc.want, tc.wantInBody)
		}
	}
}

// A channel test sends through the dialer the alerting plugin was built with,
// not one rebuilt from the server's current config: after a reload changes
// mcp.egress.private_allow, a test still answers what a real alert would.
func TestAlertChannelTestUsesAlertingPluginDialer(t *testing.T) {
	ts, rec := newReceiver(t, http.StatusOK, "ok")
	channels := []*tenant.AlertChannelConfig{{
		Name: "internal", Type: "webhook", URL: ts.URL + "/hook",
	}}

	// The plugin's dialer refuses loopback; the server's config allows it.
	strict, err := egress.New(egress.Options{})
	if err != nil {
		t.Fatal(err)
	}
	srv := alertTestServer(t, channels, "127.0.0.1/32")
	srv.SetAlertEgress(strict)
	code, result, raw := postChannelTest(t, srv, "alert-admin", `{"channel":"internal"}`)
	if code != http.StatusOK || result.Delivered || !result.Refused {
		t.Fatalf("test send = %d %s; want refused by the plugin's dialer", code, raw)
	}

	// The plugin's dialer allows loopback; the server's config does not.
	allowing, err := egress.New(egress.Options{PrivateAllow: []string{"127.0.0.1/32"}})
	if err != nil {
		t.Fatal(err)
	}
	srv = alertTestServer(t, channels)
	srv.SetAlertEgress(allowing)
	code, result, raw = postChannelTest(t, srv, "alert-admin", `{"channel":"internal"}`)
	if code != http.StatusOK || !result.Delivered || result.StatusCode != http.StatusOK {
		t.Fatalf("test send = %d %s; want delivered through the plugin's dialer", code, raw)
	}
	rec.mu.Lock()
	defer rec.mu.Unlock()
	if len(rec.bodies) != 1 {
		t.Fatalf("destination got %d requests, want 1", len(rec.bodies))
	}
}
