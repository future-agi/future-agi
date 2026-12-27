package accountpool

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// An answer that the gateway lets wait for memory until its call ends says nothing about
// the account.
func TestCodexUpstream_AWaitForMemoryIsNoFailureOfTheAccount(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, `data: {"type":"response.output_text.delta","delta":"`+strings.Repeat("x", 2*answer.SmallText)+"\"}\n\n")
	}))
	defer srv.Close()
	memory := answer.NewMemory(1)
	others, end := answer.WithMemory(t.Context(), memory, "others", answer.Weight{Work: 5, Sent: 2})
	defer end()
	body, more := io.Pipe()
	defer more.Close()
	go func() { _, _ = answer.Read(others, &http.Response{Body: body, ContentLength: 41 << 20}, 41<<20) }()
	_, _ = more.Write([]byte("x")) // the text of the others has all the memory now

	ctx, done := answer.WithMemory(t.Context(), memory, "own", answer.Weight{Work: 5, Sent: 2})
	defer done()
	ctx, cancel := context.WithTimeout(ctx, 200*time.Millisecond)
	defer cancel()
	_, err := NewCodexUpstreamProvider("tok", "acct", srv.URL, srv.Client()).ChatCompletion(ctx, codexChatRequest(t, `{"model":"gpt-5.3-codex","messages":[{"role":"user","content":"hi"}]}`))
	if ctx.Err() == nil || !models.NotTheProviders(err) {
		t.Errorf("the call ended with %v", err)
	}
}
