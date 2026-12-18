package mcp

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// An upstream MCP server that quotes back the key the gateway sent it, in an
// error body or a JSON-RPC error, does not get that key into what the
// transport returns; the rest of its text is kept.
func TestHTTPTransportErrorsOmitConfiguredCredential(t *testing.T) {
	serverKey := "mcp-upstream-key-" + strings.Repeat("5", 16)
	models.AddConfigSecrets(serverKey)

	t.Run("error body", func(t *testing.T) {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(http.StatusUnauthorized)
			fmt.Fprint(w, `{"detail":"rejected credential `+serverKey+`"}`)
		}))
		defer upstream.Close()

		transport := NewHTTPTransport(upstream.URL, AuthConfig{Type: "api_key", Header: "X-Tool-Key", Key: serverKey})
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_, err := transport.Send(ctx, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsList})
		if err == nil {
			t.Fatal("Send succeeded against a failing upstream")
		}
		if strings.Contains(err.Error(), serverKey) {
			t.Error("the transport error kept the upstream key")
		}
		if !strings.Contains(err.Error(), "rejected credential") {
			t.Errorf("the transport error lost the upstream's text: %q", strings.ReplaceAll(err.Error(), serverKey, "<key>"))
		}
	})

	t.Run("json-rpc error", func(t *testing.T) {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprint(w, `{"jsonrpc":"2.0","id":1,"error":{"code":-32001,"message":"rejected credential `+serverKey+`"}}`)
		}))
		defer upstream.Close()

		transport := NewHTTPTransport(upstream.URL, AuthConfig{Type: "bearer", Token: serverKey})
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		resp, err := transport.Send(ctx, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsList})
		if err != nil {
			t.Fatalf("Send: %v", strings.ReplaceAll(err.Error(), serverKey, "<key>"))
		}
		if resp == nil || resp.Error == nil {
			t.Fatal("the JSON-RPC error was not returned")
		}
		if strings.Contains(resp.Error.Message, serverKey) {
			t.Error("the JSON-RPC error kept the upstream key")
		}
		if !strings.Contains(resp.Error.Message, "rejected credential") {
			t.Errorf("the JSON-RPC error lost the upstream's text: %q", strings.ReplaceAll(resp.Error.Message, serverKey, "<key>"))
		}
	})
}

// An error body longer than what the transport keeps does not leave the start
// of a configured credential behind where it is cut.
func TestHTTPTransportErrorBodyOmitsCredentialAcrossTheCut(t *testing.T) {
	serverKey := "mcp-upstream-long-body-key-" + strings.Repeat("4", 16)
	models.AddConfigSecrets(serverKey)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusBadRequest)
		// The first 12 characters of the key fall inside the 4096 bytes kept.
		fmt.Fprint(w, strings.Repeat("x", 4084)+serverKey+" rest of the body")
	}))
	defer upstream.Close()

	transport := NewHTTPTransport(upstream.URL, AuthConfig{Type: "bearer", Token: serverKey})
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_, err := transport.Send(ctx, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsList})
	if err == nil {
		t.Fatal("Send succeeded against a failing upstream")
	}
	if strings.Contains(err.Error(), serverKey[:8]) {
		t.Error("the transport error kept the start of the upstream key")
	}
}

// mcpURLUser and mcpURLQueryKey are credentials written into an upstream MCP
// server's URL.
const (
	mcpURLUser     = "mcp-url-user-" + "7a7a7a7a7a7a"
	mcpURLQueryKey = "mcp-url-query-key-" + "8b8b8b8b8b8b"
)

// assertNoMCPURLCredentials fails when text still holds a credential from the
// upstream's URL.
func assertNoMCPURLCredentials(t *testing.T, where, text string) {
	t.Helper()
	masked := strings.NewReplacer(mcpURLUser, "<user>", mcpURLQueryKey, "<query-key>").Replace(text)
	if strings.Contains(text, mcpURLUser) || strings.Contains(text, mcpURLQueryKey) {
		t.Errorf("%s kept a URL credential: %s", where, masked)
	}
}

// closedMCPUpstream is the URL of a server that is no longer listening, with
// a user and a query key written into it, and the address it had.
func closedMCPUpstream(t *testing.T) (string, string) {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	addr := srv.Listener.Addr().String()
	srv.Close()
	return "http://" + mcpURLUser + "@" + addr + "/x?key=" + mcpURLQueryKey, addr
}

// A request that fails to reach the upstream returns an error without the
// credentials written into the upstream's URL.
func TestHTTPTransportRequestErrorOmitsURLCredentials(t *testing.T) {
	base, addr := closedMCPUpstream(t)
	transport := NewHTTPTransport(base, AuthConfig{})
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_, err := transport.Send(ctx, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsList})
	if err == nil {
		t.Fatal("Send succeeded against a closed server")
	}
	assertNoMCPURLCredentials(t, "the transport error", err.Error())
	if !strings.Contains(err.Error(), addr) {
		t.Errorf("the transport error lost the upstream's address: %q", err.Error())
	}
}

// A tool call that fails to reach the upstream is reported to the MCP caller,
// to the playground and in the log without the credentials written into the
// upstream's URL.
func TestToolCallFailureOmitsURLCredentials(t *testing.T) {
	base, _ := closedMCPUpstream(t)
	logs := &redactLockedBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })

	s := newTestServer(t)
	defer s.Close()
	tools := []Tool{{Name: "echo", Description: "Echo back"}}
	s.registry.RegisterServer("mock", tools)
	client := NewClient(ClientConfig{ServerID: "mock", URL: base, TransportType: "http"})
	client.transport = NewHTTPTransport(base, AuthConfig{})
	client.healthy.Store(true)
	client.tools.Store(&tools)
	s.clientsMu.Lock()
	s.clients["mock"] = client
	s.clientsMu.Unlock()

	sessionID := initializeSession(t, s)
	params, _ := json.Marshal(ToolCallParams{Name: "mock_echo", Arguments: map[string]interface{}{}})
	w := postMCP(t, s, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsCall, Params: params}, map[string]string{"MCP-Session-Id": sessionID})
	resp := decodeResponse(t, w)
	var errMsg string
	if resp.Error != nil {
		errMsg = resp.Error.Message
	} else {
		var tr ToolCallResult
		if err := json.Unmarshal(resp.Result, &tr); err == nil && tr.IsError {
			for _, c := range tr.Content {
				errMsg += c.Text
			}
		}
	}
	if errMsg == "" {
		t.Fatal("the tool call succeeded against a closed server")
	}
	assertNoMCPURLCredentials(t, "the tool call error", errMsg)
	if !strings.Contains(errMsg, "tool call failed") {
		t.Errorf("the tool call error lost its diagnosis: %q", errMsg)
	}
	if !strings.Contains(logs.String(), "mcp tool call failed") {
		t.Fatal("the failed tool call was not logged")
	}
	assertNoMCPURLCredentials(t, "the tool call log", logs.String())

	result := s.TestTool(context.Background(), "mock_echo", map[string]interface{}{})
	if result.Error == "" {
		t.Fatal("the playground call succeeded against a closed server")
	}
	assertNoMCPURLCredentials(t, "the playground error", result.Error)
}

// stdioCredential is a credential a stdio MCP server prints to stderr and
// quotes in a JSON-RPC error.
const stdioCredential = "mcp-stdio-credential-" + "9c9c9c9c9c9c9c9c"

// redactLockedBuffer is a log destination a background goroutine can write to while
// the test reads it.
type redactLockedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *redactLockedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *redactLockedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// A stdio server that prints a configured credential to stderr, and quotes it
// in a JSON-RPC error, gets it into neither the log nor the error returned.
func TestStdioTransportOmitsConfiguredCredential(t *testing.T) {
	models.AddConfigSecrets(stdioCredential)
	logs := &redactLockedBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })

	transport := NewStdioTransport(os.Args[0], []string{
		"-test.run=^TestStdioCredentialHelperProcess$",
		"--",
		"mcp-stdio-credential-echo",
	})
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := transport.Start(ctx); err != nil {
		t.Fatalf("start stdio transport: %v", err)
	}
	defer transport.Close()

	resp, err := transport.Send(ctx, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsCall})
	if err != nil {
		t.Fatalf("send request: %v", err)
	}
	if resp.Error == nil {
		t.Fatal("the JSON-RPC error was not returned")
	}
	if strings.Contains(resp.Error.Message, stdioCredential) {
		t.Error("the JSON-RPC error kept the credential")
	}
	if !strings.Contains(resp.Error.Message, "rejected credential") {
		t.Errorf("the JSON-RPC error lost the server's text: %q", strings.ReplaceAll(resp.Error.Message, stdioCredential, "<credential>"))
	}

	for deadline := time.Now().Add(5 * time.Second); !strings.Contains(logs.String(), "starting with credential"); time.Sleep(10 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the server's stderr line was not logged")
		}
	}
	if out := logs.String(); strings.Contains(out, stdioCredential) {
		t.Errorf("the stderr log kept the credential: %s", strings.ReplaceAll(out, stdioCredential, "<credential>"))
	}
}

// TestStdioCredentialHelperProcess is the stdio server for
// TestStdioTransportOmitsConfiguredCredential; it does nothing when run as a
// test.
func TestStdioCredentialHelperProcess(t *testing.T) {
	if len(os.Args) == 0 || os.Args[len(os.Args)-1] != "mcp-stdio-credential-echo" {
		return
	}
	in := bufio.NewReader(os.Stdin)
	var request Message
	if err := json.NewDecoder(in).Decode(&request); err != nil {
		os.Exit(2)
	}
	fmt.Fprintln(os.Stderr, "starting with credential "+stdioCredential)
	response := Message{JSONRPC: "2.0", ID: request.ID, Error: &RPCError{Code: -32001, Message: "rejected credential " + stdioCredential}}
	if err := json.NewEncoder(os.Stdout).Encode(response); err != nil {
		os.Exit(2)
	}
	// Stay up until the transport closes stdin.
	_, _ = in.ReadString(0)
	os.Exit(0)
}

type failingSecretTransport struct {
	err error
}

func (f *failingSecretTransport) Send(context.Context, *Message) (*Message, error) { return nil, f.err }
func (f *failingSecretTransport) Close() error                                     { return nil }
func (f *failingSecretTransport) Healthy() bool                                    { return true }

func TestMCPToolCallLogOmitsClientAndRequestSecrets(t *testing.T) {
	clientToken := "mcp-client-unshaped-token-" + strings.Repeat("a", 16)
	reqSecret := "mcp-req-unshaped-secret-" + strings.Repeat("b", 16)

	logs := &lockedBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })

	s := newTestServer(t)
	defer s.Close()
	tools := []Tool{{Name: "echo", Description: "Echo back"}}
	s.registry.RegisterServer("mock", tools)
	client := NewClient(ClientConfig{
		ServerID:      "mock",
		URL:           "http://127.0.0.1:1/mcp",
		TransportType: "http",
		Auth:          AuthConfig{Type: "bearer", Token: clientToken},
	})
	client.transport = &failingSecretTransport{
		err: errors.New("upstream rejected " + clientToken + " and " + reqSecret),
	}
	client.healthy.Store(true)
	client.tools.Store(&tools)
	s.clientsMu.Lock()
	s.clients["mock"] = client
	s.clientsMu.Unlock()

	sessionID := initializeSession(t, s)
	params, _ := json.Marshal(ToolCallParams{Name: "mock_echo", Arguments: map[string]interface{}{}})
	body, _ := json.Marshal(&Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsCall, Params: params})
	req := httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("MCP-Session-Id", sessionID)
	req = req.WithContext(models.WithLogSecrets(req.Context(), reqSecret))
	w := httptest.NewRecorder()
	s.HandlePost(w, req)

	out := logs.String()
	if !strings.Contains(out, "mcp tool call failed") {
		t.Fatal("failed mcp tool call was not logged")
	}
	if strings.Contains(out, clientToken) {
		t.Error("mcp client auth token reached tool call log")
	}
	if strings.Contains(out, reqSecret) {
		t.Error("request secret reached tool call log")
	}
	if !strings.Contains(out, "error_origin=") {
		t.Error("mcp tool call log lost error_origin attribution")
	}
}
