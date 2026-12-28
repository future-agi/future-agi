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

// The length of an answer says whether it is small. One without a length waits after what
// every answer may read, where the buffer of its connection can grow. The length of a
// stream or of a zip is not the length of the answer.
func TestTheLengthSaysWhetherAnAnswerIsSmall(t *testing.T) {
	const (
		small   = 4 * answer.SmallText // the largest with a length that is small
		unknown = answer.SmallText     // the same without a length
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
		waits    bool // before its end
	}{
		"small, with its length":          {size: small, kind: "application/json", length: true},
		"larger, with its length":         {size: small + 1, kind: "application/json", length: true, waits: true},
		"small, no length":                {size: unknown, kind: "application/json"},
		"larger, no length":               {size: small, kind: "application/json", waits: true},
		"larger, length before unzipping": {size: small, kind: "application/json", length: true, unzipped: true, waits: true},
		"small, on a stream":              {size: unknown - 100, kind: "text/event-stream"},
		"larger, on a stream":             {size: small, kind: "text/event-stream", waits: true},
		"larger, length of the stream":    {size: small - 100, kind: "text/event-stream", length: true, waits: true},
	} {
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

				if c.waits && body.read > 2*answer.SmallText {
					t.Errorf("it waits after %d bytes", body.read)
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
