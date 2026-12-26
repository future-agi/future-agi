package bedrock

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// invokeBody is the body of one InvokeModel call. It can be much larger than the
// caller's own request, because it has the files that the request names by address. So
// it lets go of its bytes, and of their room, as soon as Bedrock answers.
type invokeBody struct {
	files *namedFiles

	mu   sync.Mutex
	data []byte
	sent bool // a reader got all of it
}

// newInvokeBody loads the files of req and encodes the body. The caller closes it.
func newInvokeBody(ctx context.Context, req *models.ChatCompletionRequest) (*invokeBody, error) {
	b, ready := &invokeBody{files: newNamedFiles(ctx)}, models.Preparing(ctx)
	if err := b.encode(ctx, req); err != nil {
		b.close()
		return nil, err
	}
	ready()
	return b, nil
}

func (b *invokeBody) encode(ctx context.Context, req *models.ChatCompletionRequest) (err error) {
	br, _ := b.files.translateRequest(req)
	for b.files.measures && b.files.err == nil {
		br = nil // so that nothing holds its files in the wait
		if b.files.again() {
			br, _ = b.files.translateRequest(req)
		}
	}
	if b.files.err != nil {
		return b.files.err
	}
	models.LeaveOut(ctx, req, br.leftOut...)

	if b.data, err = json.Marshal(br); err != nil {
		return models.ErrInternal(fmt.Sprintf("bedrock: marshaling request: %v", err))
	}
	b.files.ready()
	return nil
}

// request is a POST of the body to address.
func (b *invokeBody) request(ctx context.Context, address string) (*http.Request, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, address, nil)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("bedrock: creating request: %v", err))
	}
	req.ContentLength = int64(len(b.data))
	req.GetBody = func() (io.ReadCloser, error) { return &invokeBodyReader{body: b}, nil }
	req.Body, _ = req.GetBody()
	return req, nil
}

// answered closes the body when Bedrock answers after it got all of it.
func (b *invokeBody) answered() {
	b.mu.Lock()
	sent := b.sent
	b.mu.Unlock()
	if sent {
		b.close()
	}
}

// close lets go of the bytes and gives back their room. A read after it fails.
func (b *invokeBody) close() {
	b.mu.Lock()
	b.data = nil
	b.mu.Unlock()
	b.files.close()
}

// invokeBodyReader reads the body from its start. The connection can still hold it
// when the body is closed.
type invokeBodyReader struct {
	body *invokeBody
	read int
}

var errInvokeBodyClosed = errors.New("bedrock: the request body is closed")

func (r *invokeBodyReader) Read(p []byte) (int, error) {
	r.body.mu.Lock()
	defer r.body.mu.Unlock()
	if r.body.data == nil {
		return 0, errInvokeBodyClosed
	}
	n, err := bytes.NewReader(r.body.data[r.read:]).Read(p)
	r.read += n
	r.body.sent = r.body.sent || r.read == len(r.body.data)
	return n, err
}

func (r *invokeBodyReader) Close() error { return nil }
