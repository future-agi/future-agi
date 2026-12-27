package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// The gateway registers the configured provider credentials at startup, so
// the error it logs when a provider call fails leaves out a key the upstream
// quoted back, while keeping the rest of the upstream's text.
func TestProviderErrorLogOmitsConfiguredProviderKey(t *testing.T) {
	providerKey := "operator-provider-credential-" + strings.Repeat("5", 16)
	provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "application/json")
		if !strings.HasSuffix(r.URL.Path, "/chat/completions") {
			io.WriteString(w, `{"data":[]}`) // the startup connectivity check
			return
		}
		w.WriteHeader(http.StatusUnauthorized)
		fmt.Fprintf(w, `{"error":{"message":"Incorrect API key provided: %s","type":"invalid_request_error","code":"invalid_api_key"}}`, providerKey)
	}))
	t.Cleanup(provider.Close)

	port := freePort(t)
	cfgPath := filepath.Join(t.TempDir(), "gateway.yaml")
	cfg := fmt.Sprintf(`server:
  host: 127.0.0.1
  port: %d
auth:
  enabled: false
providers:
  openai:
    base_url: %s
    api_key: "%s"
    api_format: openai
    models: [gpt-4o]
`, port, provider.URL, providerKey)
	if err := os.WriteFile(cfgPath, []byte(withTestConnectorCatalog(cfg)), 0o600); err != nil {
		t.Fatal(err)
	}

	out := &bytes.Buffer{}
	cmd := exec.Command(os.Args[0], "-config", cfgPath)
	for _, kv := range os.Environ() {
		if !strings.HasPrefix(kv, "AGENTCC_") { // they would override the config
			cmd.Env = append(cmd.Env, kv)
		}
	}
	cmd.Env = append(cmd.Env, runGatewayEnv+"=1", "GORACE="+os.Getenv("GORACE")+" atexit_sleep_ms=0")
	cmd.Stdout, cmd.Stderr = out, out
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	exited := make(chan struct{})
	go func() {
		_ = cmd.Wait()
		close(exited)
	}()
	stop := func() {
		_ = cmd.Process.Kill()
		<-exited
	}
	t.Cleanup(stop)

	url := fmt.Sprintf("http://127.0.0.1:%d", port)
	for deadline := time.Now().Add(30 * time.Second); ; time.Sleep(20 * time.Millisecond) {
		if resp, err := http.Get(url + "/readyz"); err == nil {
			b, _ := io.ReadAll(resp.Body)
			resp.Body.Close()
			if resp.StatusCode == http.StatusOK || !strings.Contains(string(b), "connector_catalog_loading") {
				break
			}
		}
		if time.Now().After(deadline) {
			stop()
			t.Fatalf("gateway did not start:\n%s", strings.ReplaceAll(out.String(), providerKey, "<key>"))
		}
	}

	resp, err := http.Post(url+"/v1/chat/completions", "application/json",
		strings.NewReader(`{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	if resp.StatusCode == http.StatusOK {
		t.Fatal("the failing provider call answered 200")
	}

	// Reading the output is safe only once the process has exited.
	stop()
	logged := out.String()
	found := 0
	scanner := bufio.NewScanner(strings.NewReader(logged))
	scanner.Buffer(make([]byte, 0, 64*1024), 1024*1024)
	for scanner.Scan() {
		var line struct {
			Msg   string `json:"msg"`
			Error string `json:"error"`
		}
		if json.Unmarshal(scanner.Bytes(), &line) != nil || line.Msg != "provider call failed" {
			continue
		}
		found++
		if strings.Contains(line.Error, providerKey) {
			t.Error("the logged provider error kept the configured provider key")
		}
		if !strings.Contains(line.Error, "Incorrect API key provided") {
			t.Errorf("the logged provider error lost its detail: %q", strings.ReplaceAll(line.Error, providerKey, "<key>"))
		}
	}
	if found == 0 {
		t.Fatalf("no provider call failure was logged:\n%s", strings.ReplaceAll(logged, providerKey, "<key>"))
	}
}
