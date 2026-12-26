package server

import (
	"io"
	"net/http"
	"strings"
	"testing"
	"time"
)

// The control plane's Connected Accounts calls present the admin token and the
// person they act for. With a dedicated admin listener they are served there,
// and only there.
func TestDedicatedAdminListenerServesAccountPools(t *testing.T) {
	srv, publicURL, adminURL := startGatewayWithAdminListener(t, "127.0.0.1:0")

	list := func(baseURL string) (int, string) {
		t.Helper()
		req, err := http.NewRequest(http.MethodGet, baseURL+"/-/account-pools", nil)
		if err != nil {
			t.Fatalf("NewRequest: %v", err)
		}
		req.Header.Set("X-Gateway-Admin-Token", srv.cfg.Admin.Token)
		req.Header.Set("X-Account-Pool-Workspace-Id", "org-1")
		req.Header.Set("X-Account-Pool-User-Id", "user-1")
		resp, err := (&http.Client{Timeout: 5 * time.Second}).Do(req)
		if err != nil {
			t.Fatalf("GET %s/-/account-pools: %v", baseURL, err)
		}
		defer resp.Body.Close()
		body, err := io.ReadAll(resp.Body)
		if err != nil {
			t.Fatalf("read body: %v", err)
		}
		return resp.StatusCode, string(body)
	}

	if code, body := list(adminURL); code != http.StatusOK || !strings.Contains(body, `"object":"list"`) {
		t.Errorf("admin GET /-/account-pools = %d (body=%s), want 200 and a list", code, body)
	}
	if code, body := list(publicURL); code != http.StatusNotFound || !strings.Contains(body, `"code":"not_found"`) {
		t.Errorf("public GET /-/account-pools = %d (body=%s), want 404 not_found", code, body)
	}
}
