package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

// TestSunsetAppsServeTheirConnections: with the embedded catalog, an app that is
// sunset answers at its path as an active one does, so a server that was added
// before goes on working. /healthz lists the active apps only.
func TestSunsetAppsServeTheirConnections(t *testing.T) {
	addrFile := filepath.Join(t.TempDir(), "addr")
	ctx, cancel := context.WithCancel(t.Context())
	var stderr syncBuffer
	done := make(chan int, 1)
	go func() { done <- run(ctx, []string{"--addr", "127.0.0.1:0", "--addr-file", addrFile}, &stderr) }()
	defer func() {
		cancel()
		<-done
	}()
	var base string
	for deadline := time.Now().Add(time.Minute); base == ""; time.Sleep(20 * time.Millisecond) {
		if b, err := os.ReadFile(addrFile); err == nil && len(b) > 0 {
			base = "http://" + strings.TrimSpace(string(b))
		} else if time.Now().After(deadline) {
			t.Fatalf("never listened: %s", stderr.String())
		}
	}

	resp, err := http.Get(base + "/healthz")
	if err != nil {
		t.Fatal(err)
	}
	var health struct{ Apps []string }
	err = json.NewDecoder(resp.Body).Decode(&health)
	resp.Body.Close()
	if err != nil || !slices.Contains(health.Apps, "google-drive") || slices.Contains(health.Apps, "quickbooks") {
		t.Errorf("/healthz lists %v, %v; want the active apps only", health.Apps, err)
	}

	for app, tool := range map[string]string{"google-drive": "", "quickbooks": "get_company_info", "aws-s3": "", "no-such-app": ""} {
		req, _ := http.NewRequest(http.MethodPost, base+"/"+app+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}`))
		req.Header.Set("Authorization", "Bearer "+testToken)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Accept", "application/json, text/event-stream")
		req.Header.Set("MCP-Protocol-Version", "2025-06-18")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if app == "no-such-app" {
			if resp.StatusCode != http.StatusNotFound {
				t.Errorf("%s: %d, want 404", app, resp.StatusCode)
			}
			continue
		}
		if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), `"inputSchema"`) || !strings.Contains(string(body), tool) {
			t.Errorf("tools/list of %s: %d %.200s", app, resp.StatusCode, body)
		}
	}
}
