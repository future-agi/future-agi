package server

import (
	"errors"
	"io"
	"log/slog"
	"net/http"
)

// heldBody is a request body that is in memory already. It reads like any other
// body, but takeBody gets the bytes themselves and leaves none behind: every copy
// of the request shares this object, so none of them keeps the bytes alive.
type heldBody struct {
	source io.Closer // the body the bytes came from, until Close
	rest   []byte    // what is not read yet
	taken  bool
}

// errBodyTaken is a fault of the gateway: code that read a body after its handler
// took it. An empty body would blame the caller, or run the call without one.
var errBodyTaken = errors.New("request body read after its handler took it")

func (b *heldBody) Read(p []byte) (int, error) {
	if b.taken {
		slog.Error(errBodyTaken.Error())
		return 0, errBodyTaken
	}
	if len(b.rest) == 0 {
		return 0, io.EOF
	}
	n := copy(p, b.rest)
	b.rest = b.rest[n:]
	return n, nil
}

// Close lets go of the source: it can hold the bytes too, when a check in front
// read them and put them back.
func (b *heldBody) Close() error {
	source := b.source
	b.source = http.NoBody
	return source.Close()
}

// peekBody returns the body of r, up to one byte past limit, and leaves it for the
// next reader. The caller must not change the bytes.
func peekBody(r *http.Request, limit int64) ([]byte, error) {
	if held, ok := r.Body.(*heldBody); ok && !held.taken {
		return held.rest, nil
	}
	raw, err := io.ReadAll(io.LimitReader(r.Body, limit+1))
	if err != nil {
		return nil, err
	}
	r.Body = &heldBody{source: r.Body, rest: raw}
	return raw, nil
}

// takeBody returns the body of r, up to one byte past limit, for its last reader:
// a later read fails with errBodyTaken when the body was held.
func takeBody(r *http.Request, limit int64) ([]byte, error) {
	held, ok := r.Body.(*heldBody)
	if !ok || held.taken {
		return io.ReadAll(io.LimitReader(r.Body, limit+1))
	}
	raw := held.rest
	held.rest, held.taken = nil, true
	return raw, nil
}
