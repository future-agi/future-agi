package server

import (
	"errors"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

type flushErrWriter struct {
	header   http.Header
	flushErr error
	flushes  int
	status   int
}

func (w *flushErrWriter) Header() http.Header         { return w.header }
func (w *flushErrWriter) WriteHeader(code int)        { w.status = code }
func (w *flushErrWriter) Write(p []byte) (int, error) { return len(p), nil }
func (w *flushErrWriter) FlushError() error {
	w.flushes++
	return w.flushErr
}

type plainNoFlushWriter struct {
	header http.Header
	status int
}

func (w *plainNoFlushWriter) Header() http.Header         { return w.header }
func (w *plainNoFlushWriter) WriteHeader(code int)        { w.status = code }
func (w *plainNoFlushWriter) Write(p []byte) (int, error) { return len(p), nil }

func TestIdempotencyResponseWriterPropagatesFlushError(t *testing.T) {
	wantErr := errors.New("client disconnected")
	base := &flushErrWriter{header: make(http.Header), flushErr: wantErr}
	iw := &idempotencyResponseWriter{ResponseWriter: base, rc: &models.RequestContext{}}

	err := http.NewResponseController(iw).Flush()
	if !errors.Is(err, wantErr) {
		t.Fatalf("ResponseController.Flush() = %v, want %v", err, wantErr)
	}
	if base.flushes != 1 {
		t.Fatalf("underlying flushes = %d, want 1", base.flushes)
	}
	if iw.status != http.StatusOK {
		t.Fatalf("status = %d, want %d", iw.status, http.StatusOK)
	}

	noFlush := &plainNoFlushWriter{header: make(http.Header)}
	iwNoFlush := &idempotencyResponseWriter{ResponseWriter: noFlush, rc: &models.RequestContext{}}
	if err := http.NewResponseController(iwNoFlush).Flush(); !errors.Is(err, http.ErrNotSupported) {
		t.Fatalf("ResponseController.Flush() on non-flushing writer = %v, want %v", err, http.ErrNotSupported)
	}
}
