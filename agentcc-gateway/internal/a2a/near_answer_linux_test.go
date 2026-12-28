//go:build amd64 || arm64

package a2a

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
)

// An agent on a server nearby answers without a length. Its answer of up to twice SmallText
// does not wait behind the large ones of others.
func TestASmallAnswerOfANearbyAgentDoesNotWait(t *testing.T) {
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
		w.(http.Flusher).Flush() // so it has no length
		_, _ = io.WriteString(w, `{"jsonrpc":"2.0","id":1,"result":{"id":"t","text":"`+strings.Repeat("a", 3*answer.SmallText/2)+`"}}`)
	}))
	defer s.Close()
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
	task, err := NewClient(&Agent{Name: "near", URL: s.URL}).SendMessage(ctx, &Message{Role: "user"})
	if err != nil || task.ID != "t" {
		t.Errorf("%v: %v", task, err)
	}
}
