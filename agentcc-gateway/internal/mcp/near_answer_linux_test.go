//go:build amd64 || arm64

package mcp

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/wire"
)

// A tool on a server nearby answers without a length. Its answer of up to twice SmallText
// does not wait behind the large ones of others, whatever the client adds to the call.
func TestASmallAnswerOfANearbyToolDoesNotWait(t *testing.T) {
	text := `{"jsonrpc":"2.0","id":1,"result":{"text":"` + strings.Repeat("a", 3*answer.SmallText/2) + `"}}`
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		w.(http.Flusher).Flush() // so it has no length
		_, _ = io.WriteString(w, text)
	}))
	defer s.Close()
	key := AuthConfig{Type: "bearer", Token: "t"}
	allowed := func(context.Context) error { return nil }
	for name, auth := range map[string]AuthConfig{"plain": key, "governed": GuardClientAuth(key, allowed)} {
		t.Run(name, func(t *testing.T) {
			memory := answer.NewMemory(1)
			memory.KeepSmall(16<<20, 16<<20)
			weight := answer.Weight{Work: 5, Sent: 2}
			others, end := answer.WithMemory(t.Context(), memory, "others", weight)
			defer end()
			arrives, more := io.Pipe()
			defer more.Close()
			go func() {
				_, _ = answer.Read(others, &http.Response{Body: arrives, ContentLength: 41 << 20}, 41<<20)
			}()
			_, _ = more.Write([]byte("x")) // the text of the others has all the room for large ones now

			own, done := answer.WithMemory(t.Context(), memory, "own", weight)
			defer done()
			ctx, cancel := context.WithTimeout(own, 10*time.Second)
			defer cancel()
			reply, err := wire.Post(ctx, wire.Exchange{Client: upstreamHTTPClient(nil, auth), URL: s.URL, ID: json.RawMessage(`1`)})
			if err != nil || len(reply.Message) != len(text) {
				t.Errorf("%d of %d bytes: %v", len(reply.Message), len(text), err)
			}
		})
	}
}
