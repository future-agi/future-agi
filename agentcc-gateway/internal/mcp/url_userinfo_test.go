package mcp

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"
)

// An upstream URL that does not parse gives the transport's fixed error, which
// quotes none of the URL.
func TestHTTPTransportUnparseableURLReturnsTheFixedError(t *testing.T) {
	secret := "mcp-unparseable-url-secret-" + strings.Repeat("q", 12)
	for name, baseURL := range map[string]string{
		"a slash in the password": "http://user:" + secret + "/rest@mcp.example.test",
		"a space in the password": "http://user:" + secret + " rest@mcp.example.test",
	} {
		t.Run(name, func(t *testing.T) {
			transport := NewHTTPTransport(baseURL, AuthConfig{})
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			_, err := transport.Send(ctx, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsList})
			if err == nil {
				t.Fatal("Send succeeded with a URL that does not parse")
			}
			if got := err.Error(); got != "create request: the server URL does not parse" {
				t.Errorf("Send error = %q, want the fixed unparseable-URL error", strings.ReplaceAll(got, secret, "<password>"))
			}
		})
	}
}
