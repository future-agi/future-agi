package main

import (
	"flag"
	"fmt"
	"math/rand/v2"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

// unusedAdminAddr returns a free loopback address whose port is below the
// ranges Linux (32768 up) and macOS (49152 up) assign for port 0. The child
// binds it about a second later; a port from those ranges could by then belong
// to a test server of another package, which would answer /healthz instead.
func unusedAdminAddr(t *testing.T) string {
	t.Helper()
	var err error
	for range 100 {
		addr := fmt.Sprintf("127.0.0.1:%d", 20000+rand.IntN(10000))
		var ln net.Listener
		if ln, err = net.Listen("tcp", addr); err != nil {
			continue // in use
		}
		if err = ln.Close(); err != nil {
			t.Fatal(err)
		}
		return addr
	}
	t.Fatalf("no free admin port: %v", err)
	return ""
}

// Exercise startup, not just YAML decoding: a parsed address has no effect
// if main still passes a constant to the HTTP listener.
func TestConfiguredAdminListener(t *testing.T) {
	if path := os.Getenv("TEST_COLLECTOR_ADMIN_CONFIG"); path != "" {
		flag.CommandLine = flag.NewFlagSet("fi-collector", flag.ExitOnError)
		os.Args = []string{"fi-collector", "-config", path}
		main()
		return
	}

	for _, source := range []string{"yaml", "env_over_yaml"} {
		t.Run(source, func(t *testing.T) {
			addr := unusedAdminAddr(t)
			dir := t.TempDir()
			path := filepath.Join(dir, "collector.yaml")
			cmd := exec.Command(os.Args[0], "-test.run=^TestConfiguredAdminListener$")
			cmd.Env = []string{
				"TEST_COLLECTOR_ADMIN_CONFIG=" + path,
				"FI_CH_URL=http://127.0.0.1:1", "FI_PG_WRITE=postgres://test@127.0.0.1:1/test",
				"FI_GRPC_ADDR=127.0.0.1:0", "FI_HTTP_ADDR=127.0.0.1:0", "FI_PRICING_CATALOGUE_URL=",
				"FI_DEAD_LETTER_FILE=" + filepath.Join(dir, "dead-letter.jsonl"),
			}
			yamlAddr := addr
			if source == "env_over_yaml" {
				yamlAddr = "127.0.0.1:0"
				cmd.Env = append(cmd.Env, "FI_ADMIN_ADDR="+addr)
			}
			if err := os.WriteFile(path, []byte(fmt.Sprintf("admin:\n  addr: %q\n", yamlAddr)), 0o600); err != nil {
				t.Fatal(err)
			}
			cmd.Stderr = os.Stderr
			if err := cmd.Start(); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = cmd.Process.Kill(); _ = cmd.Wait() })

			client := http.Client{Timeout: time.Second}
			defer client.CloseIdleConnections()
			deadline := time.Now().Add(15 * time.Second)
			for {
				resp, err := client.Get("http://" + addr + "/healthz")
				if err == nil {
					resp.Body.Close()
					if resp.StatusCode != http.StatusOK {
						t.Fatalf("/healthz returned %s", resp.Status)
					}
					return
				}
				if time.Now().After(deadline) {
					t.Fatalf("/healthz did not answer on the configured address %s: %v", addr, err)
				}
				time.Sleep(20 * time.Millisecond)
			}
		})
	}
}
