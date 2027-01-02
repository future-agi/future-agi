package mcp

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate/catalogparts"
)

type top30MCPAcceptanceIndex struct {
	Apps []struct {
		Rank           int    `json:"rank"`
		App            string `json:"app"`
		Provider       string `json:"provider"`
		ToolSourceKind string `json:"tool_source_kind"`
		CassetteKind   string `json:"cassette_kind"`
		Cassette       string `json:"cassette"`
		Workflows      []struct {
			ID    string   `json:"id"`
			Name  string   `json:"name"`
			Tools []string `json:"tools"`
		} `json:"workflows"`
	} `json:"apps"`
}

type top30MCPCassette struct {
	Format     string `json:"format"`
	Kind       string `json:"kind"`
	App        string `json:"app"`
	Provider   string `json:"provider"`
	SpecSource struct {
		Vendor     string `json:"vendor"`
		APIVersion string `json:"api_version"`
		DocsURL    string `json:"docs_url"`
		SchemaURL  string `json:"schema_url"`
		VerifiedAt string `json:"verified_at"`
	} `json:"spec_source"`
	MCP struct {
		ProtocolVersion string `json:"protocol_version"`
		ServerInfo      struct {
			Name    string `json:"name"`
			Version string `json:"version"`
		} `json:"server_info"`
		Tools []json.RawMessage `json:"tools"`
		Calls []struct {
			WorkflowID           string          `json:"workflow_id"`
			Tool                 string          `json:"tool"`
			Arguments            json.RawMessage `json:"arguments"`
			Result               json.RawMessage `json:"result"`
			AssertOutputContains []string        `json:"assert_output_contains"`
		} `json:"calls"`
	} `json:"mcp"`
}

func top30MCPRepoPath(t *testing.T, rel string) string {
	t.Helper()
	_, file, _, ok := runtime.Caller(0)
	if !ok {
		t.Fatal("runtime.Caller failed")
	}
	return filepath.Join(filepath.Dir(file), "..", "..", "..", rel)
}

func TestTop30AllVendorMCPWorkflowsAcceptanceCassetteReplay(t *testing.T) {
	catDir := top30MCPRepoPath(t, "agentcc-gateway/catalog/connectors")
	cat, err := connectors.LoadDir(catDir)
	if err != nil {
		t.Fatalf("connectors.LoadDir: %v", err)
	}
	parts := catalogparts.FromManifest(cat.Records)

	rawIndex, err := os.ReadFile(filepath.Join(catDir, "top30_acceptance_cassettes.json"))
	if err != nil {
		t.Fatalf("read top30_acceptance_cassettes.json: %v", err)
	}
	var idx top30MCPAcceptanceIndex
	if err := json.Unmarshal(rawIndex, &idx); err != nil {
		t.Fatalf("unmarshal top30_acceptance_cassettes.json: %v", err)
	}

	mcpAppsRun := 0
	mcpWorkflowsRun := map[string]bool{}
	totalCallsRun := 0

	for _, entry := range idx.Apps {
		if entry.CassetteKind != "mcp" {
			continue
		}
		entry := entry
		mcpAppsRun++
		t.Run(entry.App, func(t *testing.T) {
			appRec := cat.Records.App(entry.App)
			if appRec == nil {
				t.Fatalf("app %s not found in catalog", entry.App)
			}
			prov := appRec.Provider(entry.Provider)
			if prov == nil {
				t.Fatalf("provider %s/%s not found in catalog", entry.App, entry.Provider)
			}
			if prov.Kind != manifest.KindVendorMCP {
				t.Fatalf("provider %s/%s kind = %q, want %q", entry.App, entry.Provider, prov.Kind, manifest.KindVendorMCP)
			}

			rawCassette, err := os.ReadFile(filepath.Join(catDir, filepath.Clean(entry.Cassette)))
			if err != nil {
				t.Fatalf("read cassette %s: %v", entry.Cassette, err)
			}
			var c top30MCPCassette
			if err := json.Unmarshal(rawCassette, &c); err != nil {
				t.Fatalf("parse cassette %s: %v", entry.Cassette, err)
			}
			if c.Format != "agentcc-cassette/v1" || c.Kind != "mcp" {
				t.Fatalf("unexpected cassette format/kind: %s/%s", c.Format, c.Kind)
			}
			if !strings.HasPrefix(c.SpecSource.DocsURL, "https://") || !strings.HasPrefix(c.SpecSource.SchemaURL, "https://") {
				t.Fatalf("cassette %s missing spec_source URLs: %+v", entry.Cassette, c.SpecSource)
			}

			secretVal := "top30-fake-cred-" + entry.App + "-0123456789"
			expectHeaderName := "Authorization"
			expectHeaderVal := "Bearer " + secretVal

			// Determine expected vendor auth header from catalog manifest.
			if prov.Auth.Kind == "api_key" && len(prov.Auth.CredentialParts) > 0 {
				part := prov.Auth.CredentialParts[0]
				expectHeaderName = part.Name
				expectHeaderVal = part.Prefix + secretVal
			}

			var mu sync.Mutex
			callIdx := 0
			methodsSeen := map[string]int{}

			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost {
					http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
					return
				}
				if got := r.Header.Get(expectHeaderName); got != expectHeaderVal {
					http.Error(w, "unauthorized: wrong "+expectHeaderName, http.StatusUnauthorized)
					return
				}
				var req struct {
					JSONRPC string          `json:"jsonrpc"`
					ID      json.RawMessage `json:"id"`
					Method  string          `json:"method"`
					Params  json.RawMessage `json:"params"`
				}
				if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
					http.Error(w, "invalid json-rpc body", http.StatusBadRequest)
					return
				}
				mu.Lock()
				methodsSeen[req.Method]++
				mu.Unlock()

				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Mcp-Session-Id", "sess-"+entry.App+"-01")

				switch req.Method {
				case "initialize":
					resp := map[string]any{
						"jsonrpc": "2.0",
						"id":      req.ID,
						"result": map[string]any{
							"protocolVersion": c.MCP.ProtocolVersion,
							"capabilities":    map[string]any{"tools": map[string]any{}},
							"serverInfo":      c.MCP.ServerInfo,
						},
					}
					_ = json.NewEncoder(w).Encode(resp)
				case "notifications/initialized":
					w.WriteHeader(http.StatusAccepted)
				case "resources/list":
					_ = json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": req.ID, "result": map[string]any{"resources": []any{}}})
				case "prompts/list":
					_ = json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": req.ID, "result": map[string]any{"prompts": []any{}}})
				case "tools/list":
					resp := map[string]any{
						"jsonrpc": "2.0",
						"id":      req.ID,
						"result": map[string]any{
							"tools": c.MCP.Tools,
						},
					}
					_ = json.NewEncoder(w).Encode(resp)
				case "tools/call":
					var p struct {
						Name      string          `json:"name"`
						Arguments json.RawMessage `json:"arguments"`
					}
					if err := json.Unmarshal(req.Params, &p); err != nil {
						http.Error(w, "bad tools/call params", http.StatusBadRequest)
						return
					}
					mu.Lock()
					if callIdx >= len(c.MCP.Calls) {
						mu.Unlock()
						http.Error(w, "unexpected extra tools/call "+p.Name, http.StatusNotFound)
						return
					}
					expected := c.MCP.Calls[callIdx]
					if p.Name != expected.Tool {
						mu.Unlock()
						http.Error(w, "tool mismatch: got "+p.Name+" want "+expected.Tool, http.StatusBadRequest)
						return
					}
					callIdx++
					mu.Unlock()
					resp := map[string]any{
						"jsonrpc": "2.0",
						"id":      req.ID,
						"result":  expected.Result,
					}
					_ = json.NewEncoder(w).Encode(resp)
				default:
					http.Error(w, "unsupported method "+req.Method, http.StatusNotFound)
				}
			}))
			defer srv.Close()

			endpointURL := srv.URL + "/mcp"
			var authCfg AuthConfig
			if prov.Auth.Kind == "api_key" {
				version, declared, ok := parts.CredentialParts(entry.App, entry.Provider)
				if !ok || len(declared) == 0 {
					t.Fatalf("missing catalog credential parts for %s/%s", entry.App, entry.Provider)
				}
				sec := credtemplate.Secret{
					Type:   "api_key",
					In:     string(declared[0].In),
					Name:   declared[0].Name,
					Header: declared[0].Name,
					Value:  secretVal,
				}
				tpl, err := credtemplate.ForCatalogSecret(endpointURL, sec, parts, entry.App+"/"+entry.Provider+"@"+version)
				if err != nil {
					t.Fatalf("credtemplate.ForCatalogSecret(%s/%s): %v", entry.App, entry.Provider, err)
				}
				authCfg = AuthConfig{Template: tpl}
			} else {
				authCfg = AuthConfig{Type: "bearer", Token: secretVal}
			}

			client := NewClient(ClientConfig{
				ServerID:      "top30-" + entry.App,
				URL:           endpointURL,
				TransportType: "http",
				Era:           c.MCP.ProtocolVersion,
				Auth:          authCfg,
			})
			ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
			defer cancel()
			if err := client.Connect(ctx); err != nil {
				t.Fatalf("mcp client Connect(%s): %v", entry.App, err)
			}
			defer client.Close()

			listed := client.Tools()
			if len(listed) != len(c.MCP.Tools) {
				t.Fatalf("%s ListTools returned %d tools, want %d", entry.App, len(listed), len(c.MCP.Tools))
			}

			for _, call := range c.MCP.Calls {
				rawRes, err := client.CallToolRaw(ctx, call.Tool, call.Arguments, CallOptions{Timeout: 10 * time.Second})
				if err != nil {
					t.Fatalf("%s CallToolRaw(%s): %v", entry.App, call.Tool, err)
				}
				out := string(rawRes)
				if strings.Contains(out, secretVal) {
					t.Fatalf("%s/%s leaked credential in MCP output", entry.App, call.Tool)
				}
				for _, wantSubstr := range call.AssertOutputContains {
					if !strings.Contains(out, wantSubstr) {
						t.Fatalf("%s/%s output %q missing expected %q", entry.App, call.Tool, out, wantSubstr)
					}
				}
				mcpWorkflowsRun[call.WorkflowID] = true
				totalCallsRun++
			}

			mu.Lock()
			gotCalls := callIdx
			initCount := methodsSeen["initialize"]
			listCount := methodsSeen["tools/list"]
			mu.Unlock()
			if initCount == 0 || listCount == 0 || gotCalls != len(c.MCP.Calls) {
				t.Fatalf("%s replay counts init=%d list=%d calls=%d/%d", entry.App, initCount, listCount, gotCalls, len(c.MCP.Calls))
			}
			for _, wf := range entry.Workflows {
				if !mcpWorkflowsRun[wf.ID] {
					t.Fatalf("%s workflow %s was not exercised", entry.App, wf.ID)
				}
			}
		})
	}

	if mcpAppsRun != 20 {
		t.Fatalf("runtime_mcp apps exercised = %d, want 20", mcpAppsRun)
	}
	if len(mcpWorkflowsRun) != 20 {
		t.Fatalf("runtime_mcp workflows exercised = %d, want 20", len(mcpWorkflowsRun))
	}
	if totalCallsRun < 20 {
		t.Fatalf("runtime_mcp tool calls exercised = %d, want >= 20", totalCallsRun)
	}
}
