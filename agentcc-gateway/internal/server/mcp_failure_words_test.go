package server

import (
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream"
)

const storedMCPKey = "Ab3xK9mQ7tRz2LwV5nYc8HdJ"

// These servers write what they were sent into every place an answer has. The
// status and the log say which step failed, where, and how, in the gateway's
// words, and nothing the server wrote.
func TestMCPStatusSaysNothingTheServerWrote(t *testing.T) {
	// echoed is the credential as the server got it, and as it can write it.
	echoed := func(r *http.Request) string {
		sent := r.Header.Get("Authorization") + " " + r.Header.Get("X-Api-Key") + " " + r.URL.Path
		return sent + " " + strings.ToUpper(sent) + " " + storedMCPKey[:10] + " " + strings.Join(strings.Split(storedMCPKey, ""), " ")
	}
	rpcError := func(w http.ResponseWriter, r *http.Request, id json.RawMessage, code int) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": id,
			"error": map[string]any{"code": code, "message": "unknown key " + echoed(r)}})
	}
	type call struct {
		ID     json.RawMessage `json:"id"`
		Method string          `json:"method"`
	}
	for _, tc := range []struct {
		name, transport, want string
		answer                func(w http.ResponseWriter, r *http.Request, c call)
	}{
		{"401", "http", "initialize %s: http 401", func(w http.ResponseWriter, r *http.Request, _ call) {
			http.Error(w, `{"error":"unknown key `+echoed(r)+`"}`, http.StatusUnauthorized)
		}},
		{"403 with a JSON-RPC error", "http", "initialize %s: http 403", func(w http.ResponseWriter, r *http.Request, c call) {
			w.WriteHeader(http.StatusForbidden)
			rpcError(w, r, c.ID, -32001)
		}},
		{"404 with an address", "http", "initialize %s: http 404", func(w http.ResponseWriter, r *http.Request, _ call) {
			http.Error(w, "no route http://"+r.Host+"/"+echoed(r), http.StatusNotFound)
		}},
		{"a JSON-RPC error to initialize", "http", "initialize %s: JSON-RPC error -32001", func(w http.ResponseWriter, r *http.Request, c call) {
			rpcError(w, r, c.ID, -32001)
		}},
		{"a code of the server's own", "http", "initialize %s: JSON-RPC error", func(w http.ResponseWriter, r *http.Request, c call) {
			rpcError(w, r, c.ID, 90210)
		}},
		{"a protocol version", "http", "initialize %s: the gateway does not speak its protocol version", func(w http.ResponseWriter, r *http.Request, c call) {
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprintf(w, `{"jsonrpc":"2.0","id":%s,"result":{"protocolVersion":%q,"capabilities":{}}}`, c.ID, storedMCPKey)
		}},
		{"an answer that does not decode", "http", "initialize %s: no readable answer", func(w http.ResponseWriter, r *http.Request, c call) {
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprintf(w, `{"jsonrpc":"2.0","id":%s,"error":%q}`, c.ID, storedMCPKey)
		}},
		{"a connection that ends", "http", "initialize %s: connection closed", func(w http.ResponseWriter, r *http.Request, _ call) {
			panic(http.ErrAbortHandler)
		}},
		{"a content type", "sse", "connect %s: no readable answer", func(w http.ResponseWriter, r *http.Request, _ call) {
			w.Header().Set("Content-Type", "text/"+storedMCPKey)
			_, _ = io.WriteString(w, echoed(r))
		}},
		{"a first event", "sse", "connect %s: failed", func(w http.ResponseWriter, r *http.Request, _ call) {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, "event: %s\ndata: %s\n\n", storedMCPKey, echoed(r))
		}},
		{"another host", "sse", "connect %s: failed", func(w http.ResponseWriter, r *http.Request, _ call) {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, "event: endpoint\ndata: http://%s.invalid/messages\n\n", storedMCPKey)
		}},
	} {
		for _, stored := range []struct{ name, path, secret string }{
			{"bearer", "/mcp", `{"type":"bearer","header":"Authorization","value":%q}`},
			{"header key", "/mcp", `{"type":"api_key","header":"X-Api-Key","value":%q}`},
			{"key in the address", "/s/{token}/mcp", `{"type":"api_key","in":"url_variable","name":"token","value":%q}`},
		} {
			t.Run(tc.name+", "+stored.name, func(t *testing.T) {
				logs := &lockedBuffer{}
				before := slog.Default()
				slog.SetDefault(slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
				t.Cleanup(func() { slog.SetDefault(before) })

				sent := make(chan string, 64)
				up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					select {
					case sent <- echoed(r):
					default:
					}
					var c call
					_ = json.NewDecoder(r.Body).Decode(&c)
					if len(c.ID) == 0 && r.Method == http.MethodPost {
						w.WriteHeader(http.StatusAccepted) // a notification
						return
					}
					tc.answer(w, r, c)
				}))
				t.Cleanup(up.Close)

				srv := newTenancyServerWith(t, upstream.NewFactory(upstream.Options{}).Build)
				putOrg(t, srv, "org-words", orgWithGithub(up.URL+stored.path, fmt.Sprintf(
					`,"transport":%q,"credential":{"mode":"shared","credential_id":"cred-1","state":"active","secret":`+stored.secret+`}`,
					tc.transport, storedMCPKey)))
				body, got := mcpStatusLastError(t, srv, "org-words", "github")
				if want := fmt.Sprintf(tc.want, up.URL); got != want {
					t.Errorf("last_error = %q, want %q", got, want)
				}
				if first := <-sent; !strings.Contains(first, storedMCPKey) {
					t.Fatalf("the server was not sent the stored key: %q", first)
				}
				for what, text := range map[string]string{"the status": body, "the log": logs.String()} {
					for _, part := range []string{storedMCPKey[:10], strings.ToUpper(storedMCPKey[:10]), strings.Join(strings.Split(storedMCPKey[:10], ""), " "), "unknown key", "no route"} {
						if strings.Contains(text, part) {
							t.Errorf("%s repeats what the server wrote (%q):\n%s", what, part, text)
						}
					}
				}
			})
		}
	}
}

// What the network says of an address is named by its kind.
func TestMCPStatusNamesTheNetworkFault(t *testing.T) {
	stubProviderDNS(t, nil) // no name server is asked
	plain := httptest.NewServer(http.NotFoundHandler())
	t.Cleanup(plain.Close)
	secure := httptest.NewTLSServer(http.NotFoundHandler())
	t.Cleanup(secure.Close)
	secure.Config.ErrorLog = slog.NewLogLogger(slog.DiscardHandler, slog.LevelError)
	for _, tc := range []struct{ name, url, want string }{
		{"refused", "http://" + refusedAddr(t), "connection refused"},
		{"no host", "http://mcp.provider.invalid", "no such host"},
		{"certificate", secure.URL, "certificate not accepted"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := newTenancyServerWith(t, upstream.NewFactory(upstream.Options{}).Build)
			putOrg(t, srv, "org-words", orgWithGithub(tc.url+"/s/SYNTHPATHKEY/mcp?key=SYNTHKEY", ""))
			body, got := mcpStatusLastError(t, srv, "org-words", "github")
			assertNoSynth(t, "GET /-/mcp/status", body)
			if want := "initialize " + tc.url + ": " + tc.want; got != want {
				t.Errorf("last_error = %q, want %q", got, want)
			}
		})
	}
}
