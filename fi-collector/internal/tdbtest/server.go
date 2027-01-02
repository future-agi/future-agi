package tdbtest

import (
	"bytes"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"testing"
	"time"
)

// BinaryEnv names a trajectdb binary. Tests that need the real server skip
// without it.
const BinaryEnv = "TRAJECTDB_TEST_BINARY"

// Server is a TrajectDB of one test's own.
type Server struct{ URL string }

// Start runs the real server on a free loopback port with its data in a
// temporary directory, and stops it when the test ends.
func Start(t testing.TB) *Server {
	t.Helper()
	binary := os.Getenv(BinaryEnv)
	if binary == "" {
		t.Skipf("set %s to a trajectdb binary to run this test against a real server", BinaryEnv)
	}
	free, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	address := free.Addr().String()
	_ = free.Close()

	var log bytes.Buffer
	cmd := exec.Command(binary, "serve", "--data", filepath.Join(t.TempDir(), "data"), "--bind", address)
	cmd.Env = append(os.Environ(), "TRAJECTDB_AUTO_COST_ESTIMATION=false")
	cmd.Stdout, cmd.Stderr = &log, &log
	if err := cmd.Start(); err != nil {
		t.Fatalf("start %s: %v", binary, err)
	}
	exited := make(chan struct{})
	go func() { _ = cmd.Wait(); close(exited) }()
	t.Cleanup(func() {
		_ = cmd.Process.Signal(syscall.SIGTERM)
		select {
		case <-exited:
		case <-time.After(10 * time.Second):
			_ = cmd.Process.Kill()
			<-exited
		}
		if t.Failed() {
			t.Logf("trajectdb log:\n%s", tail(log.String(), 4000))
		}
	})

	s := &Server{URL: "http://" + address}
	for deadline := time.Now().Add(20 * time.Second); ; time.Sleep(20 * time.Millisecond) {
		if resp, err := http.Get(s.URL + "/readyz"); err == nil {
			resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				return s
			}
		}
		select {
		case <-exited:
			t.Fatalf("trajectdb stopped before it was ready:\n%s", tail(log.String(), 4000))
		default:
		}
		if time.Now().After(deadline) {
			t.Fatal("trajectdb was not ready after 20s")
		}
	}
}

// StartWithSchema is Start with the backend's own TrajectDB schema applied.
func StartWithSchema(t testing.TB) *Server {
	t.Helper()
	s := Start(t)
	_, here, _, _ := runtime.Caller(0)
	pattern := filepath.Join(filepath.Dir(here), "..", "..", "..", "futureagi", "tracer", "services", "trajectdb", "schema", "*.sql")
	files, err := filepath.Glob(pattern) // sorted: 001_, 002_, ...
	if err != nil || len(files) == 0 {
		t.Fatalf("no schema files at %s (%v)", pattern, err)
	}
	for _, file := range files {
		text, err := os.ReadFile(file)
		if err != nil {
			t.Fatal(err)
		}
		var sql strings.Builder
		for line := range strings.Lines(string(text)) {
			if !strings.HasPrefix(line, "--") {
				sql.WriteString(line)
			}
		}
		for _, statement := range strings.Split(sql.String(), ";\n") {
			if statement = strings.TrimSuffix(strings.TrimSpace(statement), ";"); statement != "" {
				s.Exec(t, statement)
			}
		}
	}
	return s
}

// Exec runs one statement and returns its answer.
func (s *Server) Exec(t testing.TB, sql string) string {
	t.Helper()
	resp, err := http.Post(s.URL, "text/plain", strings.NewReader(sql))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("HTTP %d for %s: %s", resp.StatusCode, tail(sql, 400), body)
	}
	return string(body)
}

// Rows runs a SELECT and returns its rows, numbers as json.Number.
func (s *Server) Rows(t testing.TB, sql string) []map[string]any {
	t.Helper()
	dec := json.NewDecoder(strings.NewReader(s.Exec(t, sql+" FORMAT JSONEachRow")))
	dec.UseNumber()
	var rows []map[string]any
	for dec.More() {
		var row map[string]any
		if err := dec.Decode(&row); err != nil {
			t.Fatal(err)
		}
		rows = append(rows, row)
	}
	return rows
}

func tail(s string, n int) string { return s[max(0, len(s)-n):] }
