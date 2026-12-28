package middleware

import (
	"errors"
	"net/http"
	"testing"
	"time"
)

type failingFlushWriter struct {
	header   http.Header
	flushErr error
	flushes  int
	status   int
}

func newFailingFlushWriter(err error) *failingFlushWriter {
	return &failingFlushWriter{header: make(http.Header), flushErr: err}
}

func (w *failingFlushWriter) Header() http.Header         { return w.header }
func (w *failingFlushWriter) WriteHeader(code int)        { w.status = code }
func (w *failingFlushWriter) Write(p []byte) (int, error) { return len(p), nil }
func (w *failingFlushWriter) FlushError() error {
	w.flushes++
	return w.flushErr
}

type nonFlushingWriter struct {
	header http.Header
	status int
}

func newNonFlushingWriter() *nonFlushingWriter {
	return &nonFlushingWriter{header: make(http.Header)}
}

func (w *nonFlushingWriter) Header() http.Header         { return w.header }
func (w *nonFlushingWriter) WriteHeader(code int)        { w.status = code }
func (w *nonFlushingWriter) Write(p []byte) (int, error) { return len(p), nil }

func TestMiddlewareWritersPropagateFlushError(t *testing.T) {
	wantErr := errors.New("broken pipe")

	t.Run("latencyWriter propagates FlushError and stamps headers first", func(t *testing.T) {
		base := newFailingFlushWriter(wantErr)
		lw := &latencyWriter{ResponseWriter: base, start: time.Now()}

		err := http.NewResponseController(lw).Flush()
		if !errors.Is(err, wantErr) {
			t.Fatalf("ResponseController.Flush() = %v, want %v", err, wantErr)
		}
		if base.flushes != 1 {
			t.Fatalf("underlying flushes = %d, want 1", base.flushes)
		}
		if base.Header().Get(HeaderLatencyMs) == "" {
			t.Fatalf("expected %s header to be stamped before flush", HeaderLatencyMs)
		}
	})

	t.Run("latencyWriter returns ErrNotSupported when base cannot flush", func(t *testing.T) {
		base := newNonFlushingWriter()
		lw := &latencyWriter{ResponseWriter: base, start: time.Now()}

		err := http.NewResponseController(lw).Flush()
		if !errors.Is(err, http.ErrNotSupported) {
			t.Fatalf("ResponseController.Flush() = %v, want %v", err, http.ErrNotSupported)
		}
		if base.Header().Get(HeaderLatencyMs) == "" {
			t.Fatalf("expected %s header to be stamped before flush", HeaderLatencyMs)
		}
	})

	t.Run("usageMeterResponseWriter propagates FlushError", func(t *testing.T) {
		base := newFailingFlushWriter(wantErr)
		uw := &usageMeterResponseWriter{ResponseWriter: base, status: http.StatusOK}

		err := http.NewResponseController(uw).Flush()
		if !errors.Is(err, wantErr) {
			t.Fatalf("ResponseController.Flush() = %v, want %v", err, wantErr)
		}
		if base.flushes != 1 {
			t.Fatalf("underlying flushes = %d, want 1", base.flushes)
		}
	})

	t.Run("usageMeterResponseWriter returns ErrNotSupported when base cannot flush", func(t *testing.T) {
		base := newNonFlushingWriter()
		uw := &usageMeterResponseWriter{ResponseWriter: base, status: http.StatusOK}

		err := http.NewResponseController(uw).Flush()
		if !errors.Is(err, http.ErrNotSupported) {
			t.Fatalf("ResponseController.Flush() = %v, want %v", err, http.ErrNotSupported)
		}
	})

	t.Run("internalServiceWriter propagates FlushError", func(t *testing.T) {
		base := newFailingFlushWriter(wantErr)
		iw := &internalServiceWriter{ResponseWriter: base}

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
	})

	t.Run("internalServiceWriter returns ErrNotSupported when base cannot flush", func(t *testing.T) {
		base := newNonFlushingWriter()
		iw := &internalServiceWriter{ResponseWriter: base}

		err := http.NewResponseController(iw).Flush()
		if !errors.Is(err, http.ErrNotSupported) {
			t.Fatalf("ResponseController.Flush() = %v, want %v", err, http.ErrNotSupported)
		}
	})
}
