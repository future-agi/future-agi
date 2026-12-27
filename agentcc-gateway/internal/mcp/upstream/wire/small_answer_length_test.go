package wire

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"
	"testing/synctest"

	"github.com/futureagi/agentcc-gateway/internal/answer"
)

// An answer that says it is large takes nothing of the room for small answers while it
// arrives: it waits for its place among the large ones after its first bytes. One whose
// size nobody knows before its end may begin in that room.
func TestOnlyAnAnswerOfUnknownLengthBeginsAmongTheSmallOnes(t *testing.T) {
	const (
		small   = 4 * answer.SmallText // the largest that is small
		unknown = 2 * answer.SmallText // the same without a length
		large   = small + answer.SmallText
	)
	object := func(size int) string {
		head, tail := `{"jsonrpc":"2.0","id":1,"result":{"text":"`, `"}}`
		return head + strings.Repeat("a", size-len(head)-len(tail)) + tail
	}
	for name, c := range map[string]struct {
		size     int
		kind     string
		length   bool
		unzipped bool
		begins   bool // in the room for small answers
		waits    bool // before its end, as every text above small does
	}{
		"large, with its length":          {size: large, kind: "application/json", length: true},
		"large, no length":                {size: large, kind: "application/json", begins: true},
		"large, length before unzipping":  {size: large, kind: "application/json", length: true, unzipped: true, begins: true},
		"large, length of a whole stream": {size: large, kind: "text/event-stream", length: true, begins: true},
		"small, with its length":          {size: small, kind: "application/json", length: true, begins: true},
		"small, no length":                {size: unknown - 1, kind: "application/json", begins: true},
		"small, on a stream":              {size: unknown - 100, kind: "text/event-stream", begins: true},
		"larger, no length":               {size: unknown + 1<<10, kind: "application/json", begins: true, waits: true},
		"larger, on a stream":             {size: unknown + 1<<10, kind: "text/event-stream", begins: true, waits: true},
	} {
		c.waits = c.waits || c.size > small
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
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

				text := object(c.size)
				if c.kind == "text/event-stream" {
					text = "data: " + text + "\n\n"
				}
				body := &wp03Body{Reader: strings.NewReader(text)}
				client := &http.Client{Transport: wp03RoundTrip(func(*http.Request) (*http.Response, error) {
					resp := &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {c.kind}}, Body: body, ContentLength: -1, Uncompressed: c.unzipped}
					if c.length {
						resp.ContentLength = int64(len(text))
					}
					return resp, nil
				})}
				own, done := answer.WithMemory(t.Context(), memory, "own", weight)
				defer done()
				ctx, leave := context.WithCancel(own)
				defer leave()
				ended := make(chan error, 1)
				go func() {
					_, err := Post(ctx, Exchange{Client: client, URL: "http://upstream.test", ID: json.RawMessage(`1`)})
					ended <- err
				}()
				synctest.Wait()

				if begins := body.read > min(2*answer.SmallText, len(text)-1); begins != c.begins {
					t.Errorf("read %d of %d bytes before the wait, begins in the room for small answers: %v, want %v", body.read, len(text), begins, c.begins)
				}
				select {
				case err := <-ended:
					if c.waits || err != nil {
						t.Errorf("the call ended while the others had the room: %v", err)
					}
				default:
					if !c.waits {
						t.Error("the small answer waits behind the large one")
					}
					leave()
					<-ended
				}
			})
		})
	}
}
