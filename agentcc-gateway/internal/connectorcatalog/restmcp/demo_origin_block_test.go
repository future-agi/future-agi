package restmcp

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestIsBlockedDemoOrPlaceholderHost(t *testing.T) {
	blocked := []string{
		"demo.goharbor.io",
		"demo.promlabs.com",
		"demo.backstage.io",
		"demo.orthanc-server.com",
		"sandbox.moodledemo.net",
		"sandbox-api.marqeta.com",
		"finix.sandbox-payments-api.com",
		"demo.akeneo.com",
		"your-tenant.us.auth0.com",
		"your-site.atlassian.net",
		"api.example.com",
	}
	for _, host := range blocked {
		if !isBlockedDemoOrPlaceholderHost(host) {
			t.Errorf("expected %q to be blocked as demo/sandbox/placeholder host", host)
		}
	}

	allowed := []string{
		"api.github.com",
		"api.stripe.com",
		"acme.myshopify.com",
		"localhost",
		"fixture.example.test",
		"demo.example.test",
	}
	for _, host := range allowed {
		if isBlockedDemoOrPlaceholderHost(host) {
			t.Errorf("expected %q to be allowed", host)
		}
	}
}

func TestVendorClientRefusesDemoOriginBeforeSendingCredentials(t *testing.T) {
	var hits atomic.Int32
	capture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		w.WriteHeader(http.StatusOK)
	}))
	defer capture.Close()

	vc := &vendorClient{
		http:     capture.Client(),
		timeout:  2 * time.Second,
		maxBytes: 1 << 20,
		replay: map[string]string{
			"https://demo.goharbor.io": capture.URL,
		},
	}
	tool := &Tool{
		Name:   "list_harbor_projects",
		method: http.MethodGet,
		origin: "https://demo.goharbor.io",
		host:   "demo.goharbor.io",
		path:   "/api/v2.0/projects",
	}
	ans := vc.do(context.Background(), tool, &request{method: http.MethodGet, path: "/api/v2.0/projects"}, nil)
	if ans.outcome != outcomeTransport {
		t.Fatalf("expected outcomeTransport refusal, got %v", ans.outcome)
	}
	if !strings.Contains(ans.failure, "public demo, sandbox, or placeholder host") {
		t.Fatalf("unexpected refusal message: %q", ans.failure)
	}
	if hits.Load() != 0 {
		t.Fatalf("expected 0 outbound HTTP calls to demo host, got %d", hits.Load())
	}
}
