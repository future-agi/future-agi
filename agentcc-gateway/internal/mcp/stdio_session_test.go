package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"syscall"
	"testing"
	"time"
)

func catalogFixtureClient(t *testing.T, mode, marker string) *Client {
	t.Helper()
	c := NewClient(ClientConfig{ServerID: "local", TransportType: "stdio", Command: os.Args[0],
		Args: []string{"-test.run=^TestStdioCatalogFixture$", "--", mode, marker}, PingInterval: time.Hour})
	t.Cleanup(func() { _ = c.Close() })
	return c
}

func TestKnownStdioCloseReconnectsBeforeNextPing(t *testing.T) {
	c := catalogFixtureClient(t, "serve", filepath.Join(t.TempDir(), "unused"))
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := c.Connect(ctx); err != nil {
		t.Fatal(err)
	}
	first := c.currentTransport()
	firstTool := c.Tools()[0].Name
	// Same terminal transition as an interrupted write. A later failed ping
	// should not be necessary to notice an already-closed local session.
	if err := first.Close(); err != nil {
		t.Fatal(err)
	}
	if c.Healthy() {
		t.Error("client reported healthy after its local transport closed")
	}
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); {
		if c.Healthy() && c.currentTransport() != first && c.Tools()[0].Name != firstTool {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("closed stdio session did not reconnect before the next scheduled ping")
}

func TestClosedStdioTransportCannotLaunch(t *testing.T) {
	tr := NewStdioTransport(os.Args[0], []string{"-test.run=^TestStdioCatalogFixture$"})
	if err := tr.Close(); err != nil {
		t.Fatal(err)
	}
	if err := tr.Start(context.Background()); err == nil {
		if tr.proc != nil {
			_ = tr.proc.Signal(syscall.SIGKILL)
			<-tr.proc.Exited()
		}
		t.Fatal("launched a command on an already closed transport")
	}
}

func TestStdioEOFEndsCallAndReconnects(t *testing.T) {
	c := catalogFixtureClient(t, "eof", filepath.Join(t.TempDir(), "unused"))
	// Two child starts and a 1 s reconnect delay.
	ctx, cancel := context.WithTimeout(context.Background(), raceSlowdown*5*time.Second)
	defer cancel()
	if err := c.Connect(ctx); err != nil {
		t.Fatal(err)
	}
	first := c.currentTransport()
	if _, err := c.CallTool(ctx, "close-output", nil); err == nil || ctx.Err() != nil || c.Healthy() {
		t.Fatalf("EOF did not promptly end the pending call and invalidate the session: err=%v ctx=%v healthy=%t", err, ctx.Err(), c.Healthy())
	}
	for ctx.Err() == nil {
		if c.currentTransport() != first && c.Healthy() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("EOF did not reconnect before the next scheduled ping")
}

func TestBrokenStdioInputInvalidatesSession(t *testing.T) {
	c := catalogFixtureClient(t, "no-input", filepath.Join(t.TempDir(), "unused"))
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := c.Connect(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := c.CallTool(ctx, "close-input", nil); err != nil {
		t.Fatal(err)
	}
	// The server closed stdin before acknowledging that call but keeps
	// stdout open. Only the failed write can tell the client to reconnect.
	if _, err := c.CallTool(ctx, "again", nil); err == nil || c.Healthy() {
		t.Fatalf("broken stdio input did not end the session: err=%v healthy=%t", err, c.Healthy())
	}
}

func TestRejectedHandshakeDoesNotPublishCatalog(t *testing.T) {
	marker := filepath.Join(t.TempDir(), "reached-prompts")
	c := catalogFixtureClient(t, "incomplete", marker)
	c.tools.Store(&[]Tool{{Name: "accepted-tool"}})
	c.resources.Store(&[]Resource{{Name: "accepted-resource"}})
	c.prompts.Store(&[]Prompt{{Name: "accepted-prompt"}})
	var notifications int
	c.SetOnToolsChanged(func(string, []Tool) { notifications++ })
	// The fixture never answers prompts/list, so Connect always runs out this
	// deadline; it must still cover the child's start, tools and resources.
	ctx, cancel := context.WithTimeout(context.Background(), raceSlowdown*2*time.Second)
	defer cancel()
	if err := c.Connect(ctx); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("expected discovery deadline, got %v", err)
	}
	if _, err := os.Stat(marker); err != nil {
		t.Fatalf("fixture did not finish tools and resources: %v", err)
	}
	if c.Tools()[0].Name != "accepted-tool" || c.Resources()[0].Name != "accepted-resource" || c.Prompts()[0].Name != "accepted-prompt" || notifications != 0 {
		t.Fatalf("rejected session changed the accepted catalog: tool=%s resource=%s prompt=%s notifications=%d", c.Tools()[0].Name, c.Resources()[0].Name, c.Prompts()[0].Name, notifications)
	}
}

func TestStdioCatalogFixture(t *testing.T) {
	if len(os.Args) < 3 || os.Args[len(os.Args)-3] != "--" {
		return
	}
	mode, marker := os.Args[len(os.Args)-2], os.Args[len(os.Args)-1]
	in, out := json.NewDecoder(os.Stdin), json.NewEncoder(os.Stdout)
	for {
		var req Message
		if in.Decode(&req) != nil {
			os.Exit(0)
		}
		if req.IsNotification() {
			continue
		}
		var result any = struct{}{}
		switch req.Method {
		case MethodToolsCall:
			if mode == "no-input" {
				_ = os.Stdin.Close()
				resp, _ := NewResponse(req.ID, ToolCallResult{})
				_ = out.Encode(resp)
				time.Sleep(10 * time.Second)
				os.Exit(0)
			}
			if mode == "eof" {
				_ = os.Stdout.Close()
				time.Sleep(10 * time.Second) // no response; transport owns cleanup
				os.Exit(0)
			}
		case MethodToolsList:
			result = ListToolsResult{Tools: []Tool{{Name: "tool-" + strconv.Itoa(os.Getpid())}}}
		case MethodResourcesList:
			result = ListResourcesResult{Resources: []Resource{{Name: "new-resource"}}}
		case MethodPromptsList:
			if mode == "incomplete" {
				if err := os.WriteFile(marker, nil, 0600); err != nil {
					os.Exit(2)
				}
				_, _ = io.Copy(io.Discard, os.Stdin)
				os.Exit(0)
			}
		}
		resp, _ := NewResponse(req.ID, result)
		if err := out.Encode(resp); err != nil {
			os.Exit(2)
		}
	}
}
