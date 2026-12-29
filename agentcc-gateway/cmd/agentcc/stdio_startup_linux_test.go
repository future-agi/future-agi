package main

import (
	"bytes"
	"context"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"sync"
	"syscall"
	"testing"
	"time"
)

type lockedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *lockedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *lockedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// Drive the real main during a blocked initial handshake, before Start. The
// runner is not an init process here: abrupt exit cannot hide a surviving child.
func TestSIGTERMDuringStdioStartup(t *testing.T) {
	dir := t.TempDir()
	pidFile := filepath.Join(dir, "pid")
	config := filepath.Join(dir, "config.yaml")
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := ln.Addr().(*net.TCPAddr).Port
	_ = ln.Close()
	body := fmt.Sprintf("server:\n  host: 127.0.0.1\n  port: %d\nmcp:\n  enabled: true\n  dev_insecure_state: true\n  stdio:\n    enabled: true\n    grace: 200ms\n  servers:\n    local:\n      transport: stdio\n      command: %q\n      args: ['-test.run=^TestBlockedStdioStartupFixture$', '--', %q]\n", port, os.Args[0], pidFile)
	if err := os.WriteFile(config, []byte(withTestConnectorCatalog(body)), 0600); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	var childOut lockedBuffer
	cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestGatewayMainFixture$", "--", config)
	cmd.Stdout = &childOut
	cmd.Stderr = &childOut
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if cmd.ProcessState == nil {
			_ = cmd.Process.Kill()
			_ = cmd.Wait()
		}
	}()
	var pid int
	for pid == 0 && ctx.Err() == nil {
		data, _ := os.ReadFile(pidFile)
		pid, _ = strconv.Atoi(string(data))
		if pid == 0 {
			time.Sleep(10 * time.Millisecond)
		}
	}
	if pid <= 0 {
		t.Fatalf("startup never launched fixture (ctx=%v)\nchild output:\n%s", ctx.Err(), childOut.String())
	}
	if err := cmd.Process.Signal(syscall.SIGTERM); err != nil {
		t.Fatalf("signal SIGTERM: %v\nchild output:\n%s", err, childOut.String())
	}
	exit := cmd.Wait()
	if _, err := os.Stat(fmt.Sprintf("/proc/%d", pid)); !os.IsNotExist(err) {
		_ = syscall.Kill(pid, syscall.SIGKILL) // clean up a failing control
		t.Fatalf("startup signal left the MCP child behind: gateway exit %v\nchild output:\n%s", exit, childOut.String())
	}
	if exit != nil {
		t.Fatalf("gateway exited with %v\nchild output:\n%s", exit, childOut.String())
	}
}

func TestGatewayMainFixture(t *testing.T) {
	if len(os.Args) == 4 && os.Args[2] == "--" {
		os.Args = []string{os.Args[0], "-config", os.Args[3]}
		main()
	}
}

func TestBlockedStdioStartupFixture(t *testing.T) {
	if len(os.Args) == 4 && os.Args[2] == "--" {
		tmp := os.Args[3] + ".tmp"
		if err := os.WriteFile(tmp, []byte(strconv.Itoa(os.Getpid())), 0600); err != nil {
			os.Exit(2)
		}
		if err := os.Rename(tmp, os.Args[3]); err != nil {
			os.Exit(2)
		}
		time.Sleep(60 * time.Second)
		os.Exit(0)
	}
}
