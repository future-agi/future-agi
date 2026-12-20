package grantclient

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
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
