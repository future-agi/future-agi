//go:build unix

package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// stateDirGateway is the real program in a child process, on a state folder.
type stateDirGateway struct {
	t      *testing.T
	cmd    *exec.Cmd
	url    string
	log    string
	exited chan error
}

func startStateDirGateway(t *testing.T, folder string) *stateDirGateway {
	t.Helper()
	port := freePort(t)
	dir := t.TempDir()
	g := &stateDirGateway{t: t, url: fmt.Sprintf("http://127.0.0.1:%d", port), log: filepath.Join(dir, "log"), exited: make(chan error, 1)}
	file := filepath.Join(dir, "gateway.yaml")
	// The control plane is away, and the copies of the request logs are on.
	text := fmt.Sprintf("server:\n  host: 127.0.0.1\n  port: %d\nstate_dir:\n  path: %q\n"+
		"control_plane:\n  url: http://127.0.0.1:1\nadmin:\n  token: %s\nlogging:\n  request_logging:\n    enabled: true\n",
		port, folder, testAdminToken)
	if err := os.WriteFile(file, []byte(withTestConnectorCatalog(text)), 0o600); err != nil {
		t.Fatal(err)
	}
	out, err := os.Create(g.log)
	if err != nil {
		t.Fatal(err)
	}
	defer out.Close()
	g.cmd = exec.Command(os.Args[0], "-config", file)
	for _, kv := range os.Environ() {
		if !strings.HasPrefix(kv, "AGENTCC_") { // they would override the config
			g.cmd.Env = append(g.cmd.Env, kv)
		}
	}
	// GOGC=1: garbage is collected all the time, not every few minutes.
	g.cmd.Env = append(g.cmd.Env, runGatewayEnv+"=1", "GOGC=1", "GORACE="+os.Getenv("GORACE")+" atexit_sleep_ms=0")
	g.cmd.Stdout, g.cmd.Stderr = out, out
	if err := g.cmd.Start(); err != nil {
		t.Fatal(err)
	}
	ended := make(chan struct{})
	go func() {
		g.exited <- g.cmd.Wait()
		close(ended)
	}()
	t.Cleanup(func() {
		_ = g.cmd.Process.Kill()
		<-ended
		if t.Failed() {
			t.Logf("gateway output:\n%s", g.output())
		}
	})
	return g
}

func (g *stateDirGateway) output() string {
	g.t.Helper()
	b, err := os.ReadFile(g.log)
	if err != nil {
		g.t.Fatal(err)
	}
	return string(b)
}

func (g *stateDirGateway) waitFor(what string, ok func() bool) {
	g.t.Helper()
	for deadline := time.Now().Add(time.Minute); !ok(); time.Sleep(20 * time.Millisecond) {
		if time.Now().After(deadline) {
			g.t.Fatalf("the gateway did not get to: %s", what)
		}
	}
}

// ready reports whether the gateway has started: it only waits for the control
// plane.
func (g *stateDirGateway) ready() bool {
	resp, err := http.Get(g.url + "/readyz")
	if err != nil {
		return false
	}
	defer resp.Body.Close()
	answer, _ := io.ReadAll(resp.Body)
	return strings.Contains(string(answer), "waiting for the first key sync")
}

func TestARunningGatewayKeepsItsStateFolderToItself(t *testing.T) {
	folder := filepath.Join(t.TempDir(), "state")
	first := startStateDirGateway(t, folder)
	first.waitFor("ready", first.ready)
	for range 200 { // enough to collect the garbage of the start many times
		first.ready()
	}
	mustBeInUse := func(when string) {
		t.Helper()
		if root, err := statedir.Open(folder, 1<<20); !errors.Is(err, statedir.ErrInUse) {
			if err == nil {
				root.Close()
			}
			t.Fatalf("%s: a second gateway gets the folder: %v", when, err)
		}
	}
	mustBeInUse("while the gateway runs")

	// The one that takes its place waits until the first has stopped.
	second := startStateDirGateway(t, folder)
	second.waitFor("waiting for the folder", func() bool { return strings.Contains(second.output(), "waiting for it to stop") })
	if resp, err := http.Get(second.url + "/healthz"); err != nil {
		t.Errorf("/healthz while it waits: %v", err)
	} else {
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Errorf("/healthz while it waits: %d", resp.StatusCode)
		}
	}
	if err := first.cmd.Process.Signal(syscall.SIGTERM); err != nil {
		t.Fatal(err)
	}
	if err := <-first.exited; err != nil {
		t.Fatalf("the first gateway's end: %v", err)
	}
	second.waitFor("ready", second.ready)
	if strings.Contains(second.output(), stateDirUnusable) {
		t.Fatal("the second gateway runs without the folder")
	}
	mustBeInUse("after the second gateway took over")
}

// The server has shut down, and the last request logs still wait for the
// control plane. A gateway that is killed then leaves their copies.
func TestAStoppingGatewayKeepsItsStateFolderUntilItsLastLogs(t *testing.T) {
	folder := filepath.Join(t.TempDir(), "state")
	g := startGateway(t, 30*time.Second, true, fmt.Sprintf("state_dir:\n  path: %q\n", folder))
	if err := g.chat("hi"); err != nil {
		t.Fatal(err)
	}
	g.signal(syscall.SIGTERM)
	select {
	case <-g.logsPosted:
	case <-g.exited:
		g.skipIfFlushedEarly()
		t.Fatal("the gateway exited before its last flush")
	}
	if root, err := statedir.Open(folder, 1<<20); !errors.Is(err, statedir.ErrInUse) {
		if err == nil {
			root.Close()
		}
		t.Fatalf("a second gateway gets the folder before the last logs are sent: %v", err)
	}
	_ = g.cmd.Process.Kill()
	<-g.exited
	cfg := spoolConfig("http://127.0.0.1:1")
	spool, _, _, _ := newLogSpool(cfg, nil, "", openRoot(t, folder))
	if st, err := spool.Stats(context.Background()); err != nil || st.Pending != 1 {
		t.Fatalf("the next gateway finds %+v, %v; want the log of the call", st, err)
	}
}

func TestAGatewayWaitsAMinuteForItsStateFolderAndNoLonger(t *testing.T) {
	folder := t.TempDir()
	root, err := statedir.Open(folder, 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	cfg := &config.Config{StateDir: config.StateDirConfig{Path: folder, MaxMB: 1}}
	synctest.Test(t, func(t *testing.T) {
		start := time.Now()
		if got := openStateDir(t.Context(), cfg, nil); got != nil || time.Since(start) != time.Minute {
			t.Fatalf("a folder that stays in use: %v after %v, want none after a minute", got, time.Since(start))
		}
		time.AfterFunc(45*time.Second, func() { root.Close() })
		start = time.Now()
		got := openStateDir(t.Context(), cfg, nil)
		if got == nil || time.Since(start) < 45*time.Second {
			t.Fatalf("a folder that is free after 45 seconds: %v after %v", got, time.Since(start))
		}
		got.Close()
	})
}
