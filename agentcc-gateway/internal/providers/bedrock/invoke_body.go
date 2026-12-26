package bedrock

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// invokeBody is the body of one InvokeModel call. It can be much larger than the
// caller's own request, because it has the files that the request names by address. So
// it lets go of its bytes, and of their room, as soon as Bedrock answers or can only
// still be working on it.
type invokeBody struct {
	size int

	mu       sync.Mutex
	files    *namedFiles
	data     []byte
	readers  int  // that have not read all of it
	answered bool // Bedrock answers
}

// resendTime is how long a body that was sent is kept, so that it can be sent again. A
// connection that Bedrock had already closed fails within it.
const resendTime = time.Second

// newInvokeBody loads the files of req and encodes the body. The caller closes it.
func newInvokeBody(ctx context.Context, req *models.ChatCompletionRequest) (*invokeBody, error) {
	b, ready := &invokeBody{files: newNamedFiles(ctx)}, models.Preparing(ctx)
	defer func() {
		if b.data == nil {
			b.close()
		}
	}()
	if err := b.encode(ctx, req); err != nil {
		return nil, err
	}
	if ctx.Err() != nil {
		b.close()
		return nil, models.ErrEndedBeforeSend(ctx)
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
	b.size = len(b.data)
	b.files.ready()
	return nil
}

// request is a POST of the body to address.
func (b *invokeBody) request(ctx context.Context, address string) (*http.Request, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, address, nil)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("bedrock: creating request: %v", err))
	}
	req.ContentLength = int64(b.size)
	req.GetBody = func() (io.ReadCloser, error) {
		b.mu.Lock()
		defer b.mu.Unlock()
		b.readers++
		return &invokeBodyReader{body: b}, nil
	}
	req.Body, _ = req.GetBody()
	return req, nil
}

// answer closes the body because Bedrock answers. That can be before it has all of it,
// so what is still read stays.
func (b *invokeBody) answer() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.answered = true
	if b.readers == 0 {
		b.closeLocked()
	}
}

// close lets go of the bytes and gives back their room. A read after it fails.
func (b *invokeBody) close() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.closeLocked()
}

func (b *invokeBody) closeLocked() {
	b.data = nil
	b.files.close()
}

// invokeBodyReader reads the body from its start. The connection can still hold it
// when the body is closed.
type invokeBodyReader struct {
	body *invokeBody
	read int
	done bool
}

var errInvokeBodyClosed = errors.New("bedrock: the request body is closed")

func (r *invokeBodyReader) Read(p []byte) (int, error) {
	b := r.body
	b.mu.Lock()
	defer b.mu.Unlock()
	switch {
	case r.read == b.size:
		return 0, io.EOF
	case b.data == nil || r.done:
		return 0, errInvokeBodyClosed
	}
	n := copy(p, b.data[r.read:])
	if r.read += n; r.read == b.size {
		r.doneLocked()
	}
	return n, nil
}

func (r *invokeBodyReader) Close() error {
	r.body.mu.Lock()
	defer r.body.mu.Unlock()
	r.doneLocked()
	return nil
}

func (r *invokeBodyReader) doneLocked() {
	if r.done {
		return
	}
	r.done = true
	b := r.body
	if b.readers--; b.readers > 0 || b.data == nil {
		return
	}
	if b.answered {
		b.closeLocked()
		return
	}
	time.AfterFunc(resendTime, func() {
		b.mu.Lock()
		defer b.mu.Unlock()
		if b.readers == 0 {
			b.closeLocked()
		}
	})
}
