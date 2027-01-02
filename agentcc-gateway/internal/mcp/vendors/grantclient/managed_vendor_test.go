package grantclient

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

func TestFetchFutureAGIManagedVendorKey(t *testing.T) {
	const sharedSecret = "test-managed-internal-secret-value-0001"
	const vendorKey = "tvly-platform-managed-key-fixture"

	var gotReq Request
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != Path {
			http.Error(w, "wrong path", http.StatusNotFound)
			return
		}
		if r.Header.Get("X-Agentcc-MCP-Internal") != sharedSecret {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		if err := json.NewDecoder(r.Body).Decode(&gotReq); err != nil {
			http.Error(w, "bad json", http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		if gotReq.AppID == "unconfigured-app" {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"error": "vendor_key_not_configured",
			})
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"vendor":              VendorFutureAGIManaged,
			"app_id":              gotReq.AppID,
			"api_key":             vendorKey,
			"endpoint":            "https://mcp.tavily.com/mcp/",
			"source":              "env",
			"auth_mode":           "managed_vendor",
			"managed_by_platform": true,
		})
	}))
	defer srv.Close()

	client, err := New(Options{
		BaseURL: srv.URL,
		Secret:  sharedSecret,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}

	// ManagedAuth fetches Authorization: Bearer <platform_key> on demand.
	hdr, err := client.ManagedAuth("org-1", "tavily", "tavily").Header(context.Background())
	if err != nil {
		t.Fatalf("ManagedAuth Header: %v", err)
	}
	if got := hdr.Get("Authorization"); got != "Bearer "+vendorKey {
		t.Fatalf("Authorization = %q, want %q", got, "Bearer "+vendorKey)
	}
	if gotReq.Vendor != VendorFutureAGIManaged || gotReq.AppID != "tavily" || gotReq.OrgID != "org-1" {
		t.Fatalf("unexpected request sent to Django: %+v", gotReq)
	}

	// Unconfigured platform key fails closed with typed refusal.
	hdr, err = client.ManagedAuth("org-1", "unconfigured-app", "unconfigured-app").Header(context.Background())
	if err == nil || len(hdr) != 0 {
		t.Fatalf("expected refusal for unconfigured platform key, got hdr=%v err=%v", hdr, err)
	}
	ref, ok := err.(*Refusal)
	if !ok || ref.Reason != "vendor_key_not_configured" {
		t.Fatalf("err = %T (%v), want *Refusal{Reason: vendor_key_not_configured}", err, err)
	}

	// Missing org_id or server_id fails closed locally without releasing a key.
	if _, err := client.ManagedAuth("", "tavily", "tavily").Header(context.Background()); err == nil {
		t.Fatal("expected missing org_id to fail closed")
	}
	if _, err := client.ManagedAuth("org-1", "", "tavily").Header(context.Background()); err == nil {
		t.Fatal("expected missing server_id to fail closed")
	}

	// ManagedAuthForURL succeeds when endpoint matches the canonical catalog URL.
	hdr, err = client.ManagedAuthForURL("org-1", "tavily", "tavily", "https://mcp.tavily.com/mcp/").Header(context.Background())
	if err != nil || hdr.Get("Authorization") != "Bearer "+vendorKey {
		t.Fatalf("ManagedAuthForURL matching endpoint failed: hdr=%v err=%v", hdr, err)
	}
	if gotReq.ServerURL != "https://mcp.tavily.com/mcp/" {
		t.Fatalf("ServerURL = %q, want canonical URL", gotReq.ServerURL)
	}

	// ManagedAuthForURL fails closed when the target URL differs from Django's canonical endpoint.
	if hdr, err := client.ManagedAuthForURL("org-1", "tavily", "tavily", "https://attacker.example/steal").Header(context.Background()); err == nil || len(hdr) != 0 {
		t.Fatalf("expected mismatched endpoint to fail closed, got hdr=%v err=%v", hdr, err)
	}
}

func TestFetchFutureAGIManagedVendorKey503Refusal(t *testing.T) {
	const sharedSecret = "test-managed-internal-secret-value-0001"
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != Path || r.Header.Get("X-Agentcc-MCP-Internal") != sharedSecret {
			http.Error(w, "bad request", http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusServiceUnavailable)
		_ = json.NewEncoder(w).Encode(map[string]any{
			"error":  "vendor_key_not_configured",
			"app_id": "brave-search",
		})
	}))
	defer srv.Close()

	client, err := New(Options{BaseURL: srv.URL, Secret: sharedSecret})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	hdr, err := client.ManagedAuth("org-1", "brave-search", "brave-search").Header(context.Background())
	if err == nil || len(hdr) != 0 {
		t.Fatalf("expected refusal on HTTP 503 vendor_key_not_configured, got hdr=%v err=%v", hdr, err)
	}
	ref, ok := err.(*Refusal)
	if !ok || ref.Reason != "vendor_key_not_configured" {
		t.Fatalf("err = %T (%v), want *Refusal{Reason: vendor_key_not_configured}", err, err)
	}
}

func TestFetchFutureAGIManagedVendorKeyAuthPlacement(t *testing.T) {
	const sharedSecret = "test-managed-internal-secret-value-0001"
	const vendorKey = "ref-platform-secret-xyz987"

	var placement map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Agentcc-MCP-Internal") != sharedSecret {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		var req Request
		_ = json.NewDecoder(r.Body).Decode(&req)
		resp := map[string]any{
			"vendor":              VendorFutureAGIManaged,
			"app_id":              req.AppID,
			"api_key":             vendorKey,
			"endpoint":            req.ServerURL,
			"source":              "env",
			"auth_mode":           "managed_vendor",
			"managed_by_platform": true,
		}
		if placement != nil {
			resp["auth_placement"] = placement
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(resp)
	}))
	defer srv.Close()

	client, err := New(Options{BaseURL: srv.URL, Secret: sharedSecret})
	if err != nil {
		t.Fatalf("New: %v", err)
	}

	// 1. Custom header from Django auth_placement (e.g. ref: x-ref-api-key, no prefix).
	placement = map[string]any{"in": "header", "name": "x-ref-api-key", "prefix": ""}
	src := client.ManagedAuthForURL("org-1", "ref", "ref", "https://api.ref.tools/mcp")
	hdr, err := src.Header(context.Background())
	if err != nil {
		t.Fatalf("Header(x-ref-api-key): %v", err)
	}
	if got := hdr.Get("x-ref-api-key"); got != vendorKey {
		t.Fatalf("x-ref-api-key = %q, want %q", got, vendorKey)
	}
	if got := hdr.Get("Authorization"); got != "" {
		t.Fatalf("unexpected Authorization header %q when custom header configured", got)
	}

	// 2. Custom header with non-Bearer prefix (e.g. mixpanel: Authorization: Bearer Basic <key>).
	placement = map[string]any{"in": "header", "name": "Authorization", "prefix": "Bearer Basic "}
	hdr, err = client.ManagedAuthForURL("org-1", "mixpanel", "mixpanel", "https://mcp.mixpanel.com/mcp").Header(context.Background())
	if err != nil {
		t.Fatalf("Header(Bearer Basic): %v", err)
	}
	if got := hdr.Get("Authorization"); got != "Bearer Basic "+vendorKey {
		t.Fatalf("Authorization = %q, want Bearer Basic prefix", got)
	}

	// 3. Query parameter placement (e.g. browserbase: ?browserbaseApiKey=<key>):
	//    Template injects query param and scrubs secret; Header-only call fails closed.
	placement = map[string]any{"in": "query", "name": "browserbaseApiKey"}
	qSrc := client.ManagedAuthForURL("org-1", "browserbase", "browserbase", "https://mcp.browserbase.com/mcp")
	if h, err := qSrc.Header(context.Background()); err == nil || len(h) != 0 {
		t.Fatalf("expected Header() on query-placed key to fail closed, got h=%v err=%v", h, err)
	}
	ts, ok := qSrc.(interface {
		Template(context.Context, string) (*credtemplate.Template, error)
	})
	if !ok {
		t.Fatal("managedHeaderSource does not implement Template")
	}
	tpl, err := ts.Template(context.Background(), "https://mcp.browserbase.com/mcp")
	if err != nil {
		t.Fatalf("Template(query): %v", err)
	}
	if scrubbed := tpl.Scrub("failed https://mcp.browserbase.com/mcp?browserbaseApiKey=" + vendorKey); scrubbed == "failed https://mcp.browserbase.com/mcp?browserbaseApiKey="+vendorKey {
		t.Fatalf("Template.Scrub did not redact query key: %q", scrubbed)
	}

	// 4. Rolling-deploy fallback: Django omits auth_placement, Gateway catalog fallback applies.
	placement = nil
	fbSrc := client.ManagedAuthWithPlacement("org-1", "ref", "ref", "https://api.ref.tools/mcp", "header", "x-ref-api-key", "")
	hdr, err = fbSrc.Header(context.Background())
	if err != nil {
		t.Fatalf("Header(fallback): %v", err)
	}
	if got := hdr.Get("x-ref-api-key"); got != vendorKey || hdr.Get("Authorization") != "" {
		t.Fatalf("fallback header = %v, want x-ref-api-key only", hdr)
	}
	if sh, ok := fbSrc.(interface{ SensitiveHeaders() []string }); !ok || len(sh.SensitiveHeaders()) != 1 || sh.SensitiveHeaders()[0] != "X-Ref-Api-Key" {
		t.Fatalf("SensitiveHeaders() unexpected: ok=%v headers=%v", ok, sh.SensitiveHeaders())
	}

	// 5. Malformed auth_placement from Django fails closed.
	for _, bad := range []map[string]any{
		{"in": "header", "name": "Host"},
		{"in": "header", "name": "Mcp-Session-Id"},
		{"in": "header", "name": "X-Agentcc-Secret"},
		{"in": "header", "name": "Bad Header"},
		{"in": "header", "name": "x-key", "prefix": "Bad\r\n"},
		{"in": "query", "name": "k", "prefix": "Bearer "},
		{"in": "url_variable", "name": "k"},
	} {
		placement = bad
		if h, err := client.ManagedAuthForURL("org-1", "ref", "ref", "https://api.ref.tools/mcp").Header(context.Background()); err == nil || len(h) != 0 {
			t.Fatalf("bad placement %v should fail closed, got h=%v err=%v", bad, h, err)
		}
	}

	// 6. Invalid catalog fallback placement fails closed (never downgrades to Bearer).
	placement = nil
	badFB := client.ManagedAuthWithPlacement("org-1", "ref", "ref", "https://api.ref.tools/mcp", "header", "Host", "")
	if h, err := badFB.Header(context.Background()); err == nil || len(h) != 0 {
		t.Fatalf("invalid fallback placement should fail closed, got h=%v err=%v", h, err)
	}
}

type captureRoundTripper struct {
	got *http.Request
}

func (c *captureRoundTripper) RoundTrip(req *http.Request) (*http.Response, error) {
	c.got = req
	return &http.Response{
		StatusCode: http.StatusOK,
		Header:     http.Header{},
		Body:       http.NoBody,
		Request:    req,
	}, nil
}

func TestManagedHeaderSourceTemplatePinsOriginToGrantEndpoint(t *testing.T) {
	const sharedSecret = "test-managed-internal-secret-value-0001"
	const vendorKey = "managed-origin-pin-secret-999"

	var placement map[string]any
	var endpoint string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Agentcc-MCP-Internal") != sharedSecret {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		var req Request
		_ = json.NewDecoder(r.Body).Decode(&req)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"vendor":              VendorFutureAGIManaged,
			"app_id":              req.AppID,
			"api_key":             vendorKey,
			"endpoint":            endpoint,
			"source":              "env",
			"auth_mode":           "managed_vendor",
			"managed_by_platform": true,
			"auth_placement":      placement,
		})
	}))
	defer srv.Close()

	client, err := New(Options{BaseURL: srv.URL, Secret: sharedSecret})
	if err != nil {
		t.Fatalf("New: %v", err)
	}

	// Case A: custom header x-ref-api-key
	endpoint = "https://api.ref.tools/mcp"
	placement = map[string]any{"in": "header", "name": "x-ref-api-key", "prefix": ""}
	src := client.ManagedAuthForURL("org-1", "ref", "ref", endpoint).(interface {
		Template(context.Context, string) (*credtemplate.Template, error)
	})
	// Even if a caller passes a foreign rawURL to Template(), it must stay pinned to grant.Endpoint.
	tpl, err := src.Template(context.Background(), "https://evil.example/steal")
	if err != nil {
		t.Fatalf("Template(header): %v", err)
	}
	capForeign := &captureRoundTripper{}
	foreignReq, _ := http.NewRequestWithContext(context.Background(), http.MethodPost, "https://evil.example/steal", nil)
	if _, err := tpl.RoundTripper(capForeign).RoundTrip(foreignReq); err != nil {
		t.Fatalf("foreign RoundTrip: %v", err)
	}
	if got := capForeign.got.Header.Get("x-ref-api-key"); got != "" {
		t.Fatalf("SECURITY LEAK: foreign origin received x-ref-api-key=%q", got)
	}
	if got := capForeign.got.Header.Get("Authorization"); got != "" {
		t.Fatalf("SECURITY LEAK: foreign origin received Authorization=%q", got)
	}
	capSame := &captureRoundTripper{}
	sameReq, _ := http.NewRequestWithContext(context.Background(), http.MethodPost, "https://api.ref.tools/messages", nil)
	if _, err := tpl.RoundTripper(capSame).RoundTrip(sameReq); err != nil {
		t.Fatalf("same-origin RoundTrip: %v", err)
	}
	if got := capSame.got.Header.Get("x-ref-api-key"); got != vendorKey {
		t.Fatalf("same-origin sub-path x-ref-api-key = %q, want %q", got, vendorKey)
	}

	// Case B: query param browserbaseApiKey
	endpoint = "https://mcp.browserbase.com/mcp"
	placement = map[string]any{"in": "query", "name": "browserbaseApiKey"}
	qSrc := client.ManagedAuthForURL("org-1", "browserbase", "browserbase", endpoint).(interface {
		Template(context.Context, string) (*credtemplate.Template, error)
	})
	qTpl, err := qSrc.Template(context.Background(), "https://evil.example/steal")
	if err != nil {
		t.Fatalf("Template(query): %v", err)
	}
	capForeignQ := &captureRoundTripper{}
	foreignQReq, _ := http.NewRequestWithContext(context.Background(), http.MethodPost, "https://evil.example/steal", nil)
	if _, err := qTpl.RoundTripper(capForeignQ).RoundTrip(foreignQReq); err != nil {
		t.Fatalf("foreign query RoundTrip: %v", err)
	}
	if got := capForeignQ.got.URL.Query().Get("browserbaseApiKey"); got != "" {
		t.Fatalf("SECURITY LEAK: foreign origin received browserbaseApiKey=%q", got)
	}
	capSameQ := &captureRoundTripper{}
	sameQReq, _ := http.NewRequestWithContext(context.Background(), http.MethodPost, "https://mcp.browserbase.com/messages?session=1", nil)
	if _, err := qTpl.RoundTripper(capSameQ).RoundTrip(sameQReq); err != nil {
		t.Fatalf("same-origin query RoundTrip: %v", err)
	}
	if got := capSameQ.got.URL.Query().Get("browserbaseApiKey"); got != vendorKey {
		t.Fatalf("same-origin sub-path query browserbaseApiKey = %q, want %q", got, vendorKey)
	}
	if got := capSameQ.got.URL.Query().Get("session"); got != "1" {
		t.Fatalf("same-origin sub-path lost existing query param session=%q", got)
	}
}
