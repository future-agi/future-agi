package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/translation"
)

// At the instant headers commit, verify that startup has already consumed
// the provider's error. The relay can now get it only from the saved channel.
type startupErrorRecorder struct {
	*httptest.ResponseRecorder
	original <-chan error
	queued   int
}

func (w *startupErrorRecorder) WriteHeader(status int) {
	w.queued = len(w.original)
	w.ResponseRecorder.WriteHeader(status)
}

func TestCompletionStreamDrainsBufferedChunksAndSanitizesError(t *testing.T) {
	rawTransportDetail := "internal dial tcp 10.0.0.5:443 refused"
	wrappedErr := fmt.Errorf("%s: %w", rawTransportDetail, models.ErrUpstreamProvider(http.StatusBadGateway, "upstream stream failed"))
	for i := range 20 {
		h, p := reconciliationHandler(t)
		rc := reconciliationRC(t)
		rc.Request.Stream, rc.IsStream = true, true
		chunks := make(chan models.StreamChunk, 2)
		errs := make(chan error, 1)
		chunks <- firstTestChunk()
		second := firstTestChunk()
		second.ID = "chunk-2"
		secondText := "second-buffered"
		second.Choices[0].Delta.Content = &secondText
		second.Usage = &models.Usage{PromptTokens: 11, CompletionTokens: 7, TotalTokens: 18}
		chunks <- second
		errs <- wrappedErr
		close(errs)
		close(chunks)
		p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
			return chunks, errs
		}
		w := httptest.NewRecorder()
		h.handleCompletionStream(t.Context(), w, rc, p)
		body := w.Body.String()
		firstAt := strings.Index(body, "partial")
		secondAt := strings.Index(body, "second-buffered")
		errAt := strings.Index(body, `"error"`)
		if w.Code != http.StatusOK || firstAt < 0 || secondAt <= firstAt || errAt <= secondAt {
			t.Fatalf("iter %d: status=%d firstAt=%d secondAt=%d errAt=%d body=%s", i, w.Code, firstAt, secondAt, errAt, body)
		}
		if strings.Contains(body, rawTransportDetail) || strings.Contains(body, "10.0.0.5") || strings.Contains(body, `"internal_error"`) {
			t.Fatalf("iter %d: response body reflected raw error detail: %s", i, body)
		}
		if !strings.Contains(body, "upstream stream failed") {
			t.Fatalf("iter %d: expected sanitized upstream error in body: %s", i, body)
		}
		if rc.Response == nil || rc.Response.Usage == nil || rc.Response.Usage.CompletionTokens != 7 {
			t.Fatalf("iter %d: expected usage from drained chunk, got %+v", i, rc.Response)
		}
	}
}

func TestCompletionStreamErrorOnOpenChunksReturnsImmediately(t *testing.T) {
	h, p := reconciliationHandler(t)
	rc := reconciliationRC(t)
	rc.Request.Stream, rc.IsStream = true, true
	chunks := make(chan models.StreamChunk, 1)
	errs := make(chan error, 1)
	failure := models.ErrUpstreamProvider(http.StatusBadGateway, "upstream failed")
	chunks <- firstTestChunk()
	// Intentionally leave chunks open when delivering the terminal error.
	errs <- failure
	p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
		return chunks, errs
	}
	done := make(chan struct{})
	w := httptest.NewRecorder()
	go func() {
		defer close(done)
		h.handleCompletionStream(t.Context(), w, rc, p)
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("handleCompletionStream blocked waiting for chunks to close after errCh error")
	}
	body := w.Body.String()
	if w.Code != http.StatusOK || !strings.Contains(body, "partial") || !strings.Contains(body, "upstream failed") {
		t.Fatalf("status=%d body=%s", w.Code, body)
	}
}

func TestWaitForFirstStreamChunkSkipsEmptyAckOnQueuedError(t *testing.T) {
	retryable := models.ErrTooManyRequests("primary rate limit")
	for i := range 20 {
		chunks := make(chan models.StreamChunk, 1)
		errs := make(chan error, 1)
		chunks <- models.StreamChunk{Acknowledgement: true}
		errs <- retryable
		close(errs)
		close(chunks)
		first, err := waitForFirstStreamChunk(t.Context(), chunks, errs)
		if first != nil || err != retryable {
			t.Fatalf("iter %d: got first=%+v err=%v, want nil and %v", i, first, err, retryable)
		}
	}
}

func TestGenAITranslatedStreamFlushesToolsOnlyOnCleanEnd(t *testing.T) {
	gemini, ok := translation.InboundFor("google")
	if !ok {
		t.Fatal("google translator not registered")
	}
	for _, tc := range []struct {
		name string
		args string
		fail bool
	}{
		{"interrupted arguments", `{"city":`, true},
		{"complete arguments before failure", `{"city":"Paris"}`, true},
		{"clean close", `{"city":"Paris"}`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h, p := reconciliationHandler(t)
			p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
				chunks, errs := make(chan models.StreamChunk, 2), make(chan error, 1)
				chunks <- firstTestChunk()
				chunks <- models.StreamChunk{Choices: []models.StreamChoice{{
					Delta: models.Delta{ToolCalls: []models.ToolCallDelta{{
						Function: &models.FunctionCallDelta{Name: "weather", Arguments: tc.args},
					}}},
				}}}
				if tc.fail {
					errs <- common.ReadError(io.ErrUnexpectedEOF, 0, "stream read")
				}
				close(errs)
				close(chunks)
				return chunks, errs
			}
			rc := reconciliationRC(t)
			rc.Request.Stream, rc.IsStream = true, true
			w := httptest.NewRecorder()
			h.handleGenAIStreamViaCanonical(t.Context(), w, rc, p, gemini, rc.Request)
			body := w.Body.String()
			if w.Code != http.StatusOK || !strings.Contains(body, "partial") ||
				strings.Contains(body, `"functionCall"`) != !tc.fail || strings.Contains(body, `"STOP"`) != !tc.fail ||
				strings.Contains(body, `"error"`) != tc.fail || (len(rc.Errors) > 0) != tc.fail {
				t.Fatalf("status=%d errors=%v body=%s", w.Code, rc.Errors, body)
			}
		})
	}
}

// A provider such as Cohere can buffer output chunks and then queue a read
// error before the GenAI stream handler runs. Startup must treat that stream
// as started, forward the queued output, account for its usage, and emit the
// terminal error in-stream; a zero-chunk refusal still fails at HTTP startup.
func TestGenAITranslatedStreamStartupPreservesBufferedChunkAndUsageOnQueuedError(t *testing.T) {
	gemini, ok := translation.InboundFor("google")
	if !ok {
		t.Fatal("google translator not registered")
	}

	t.Run("prebuffered chunk with explicit usage and queued read error", func(t *testing.T) {
		h, p := reconciliationHandler(t)
		for i := 0; i < 50; i++ {
			capture := &capturePlugin{}
			h.engine = pipeline.NewEngine(capture)
			p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
				chunks := make(chan models.StreamChunk, 2)
				errs := make(chan error, 1)
				text := "buffered output"
				chunks <- models.StreamChunk{
					ID:    "c1",
					Model: "m",
					Choices: []models.StreamChoice{{
						Delta: models.Delta{Role: "assistant", Content: &text},
					}},
					Usage: &models.Usage{PromptTokens: 4, CompletionTokens: 3, TotalTokens: 7},
				}
				errs <- common.ReadError(io.ErrUnexpectedEOF, 0, "cohere: stream read")
				close(errs)
				close(chunks)
				return chunks, errs
			}

			rc := models.AcquireRequestContext()
			rc.Provider = "p"
			rc.Model = "m"
			rc.IsStream = true
			rc.RequestHeaders = http.Header{}
			w := httptest.NewRecorder()
			h.handleGenAIStreamViaCanonical(context.Background(), w, rc, p, gemini, &models.ChatCompletionRequest{Model: "m", Stream: true})
			rc.Release()

			if w.Code != http.StatusOK {
				t.Fatalf("run %d: status = %d, want 200 SSE (body: %s)", i, w.Code, w.Body.String())
			}
			body := w.Body.String()
			outIdx := strings.Index(body, "buffered output")
			errIdx := strings.Index(body, `"error"`)
			if outIdx < 0 {
				t.Fatalf("run %d: queued chunk output was discarded: %s", i, body)
			}
			if errIdx < 0 {
				t.Fatalf("run %d: queued terminal error was not emitted in-stream: %s", i, body)
			}
			if outIdx > errIdx {
				t.Fatalf("run %d: terminal error preceded buffered chunk output: %s", i, body)
			}
			if capture.runs.Load() != 1 {
				t.Fatalf("run %d: post-plugins ran %d times, want 1", i, capture.runs.Load())
			}
			gotUsage := capture.usage.Load()
			if gotUsage == nil || gotUsage.PromptTokens != 4 || gotUsage.CompletionTokens != 3 || gotUsage.TotalTokens != 7 {
				t.Fatalf("run %d: accounted usage = %+v, want 4/3/7", i, gotUsage)
			}
		}
	})

	t.Run("prebuffered text chunk without explicit usage still estimates usage", func(t *testing.T) {
		h, p := reconciliationHandler(t)
		for i := 0; i < 20; i++ {
			capture := &capturePlugin{}
			h.engine = pipeline.NewEngine(capture)
			p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
				chunks := make(chan models.StreamChunk, 2)
				errs := make(chan error, 1)
				text := "buffered text before read failure"
				chunks <- models.StreamChunk{
					ID:    "c1",
					Model: "m",
					Choices: []models.StreamChoice{{
						Delta: models.Delta{Role: "assistant", Content: &text},
					}},
				}
				errs <- common.ReadError(io.ErrUnexpectedEOF, 0, "cohere: stream read")
				close(errs)
				close(chunks)
				return chunks, errs
			}

			rc := models.AcquireRequestContext()
			rc.Provider = "p"
			rc.Model = "m"
			rc.IsStream = true
			rc.RequestHeaders = http.Header{}
			w := httptest.NewRecorder()
			h.handleGenAIStreamViaCanonical(context.Background(), w, rc, p, gemini, &models.ChatCompletionRequest{
				Model:    "m",
				Stream:   true,
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
			})
			rc.Release()

			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "buffered text before read failure") || !strings.Contains(w.Body.String(), `"error"`) {
				t.Fatalf("run %d: status=%d body=%s, want 200 SSE with chunk then error", i, w.Code, w.Body.String())
			}
			gotUsage := capture.usage.Load()
			if gotUsage == nil || gotUsage.CompletionTokens <= 0 {
				t.Fatalf("run %d: accounted usage = %+v, want positive estimated completion tokens", i, gotUsage)
			}
		}
	})

	t.Run("zero-chunk refusal control remains an HTTP 400 startup error", func(t *testing.T) {
		h, p := reconciliationHandler(t)
		for i := 0; i < 20; i++ {
			capture := &capturePlugin{}
			h.engine = pipeline.NewEngine(capture)
			p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
				chunks := make(chan models.StreamChunk, 1)
				errs := make(chan error, 1)
				errs <- models.ErrToolRefusal("unsupported_tool_policy", "cohere cannot enforce required tool_choice")
				close(errs)
				close(chunks)
				return chunks, errs
			}

			rc := models.AcquireRequestContext()
			rc.Provider = "p"
			rc.Model = "m"
			rc.IsStream = true
			rc.RequestHeaders = http.Header{}
			w := httptest.NewRecorder()
			h.handleGenAIStreamViaCanonical(context.Background(), w, rc, p, gemini, &models.ChatCompletionRequest{Model: "m", Stream: true})
			rc.Release()

			if w.Code != http.StatusBadRequest {
				t.Fatalf("run %d: status = %d, want 400 (body: %s)", i, w.Code, w.Body.String())
			}
			if !json.Valid(w.Body.Bytes()) || !strings.Contains(w.Body.String(), "tool_choice") {
				t.Fatalf("run %d: body = %s, want JSON 400 refusal", i, w.Body.String())
			}
			if capture.usage.Load() != nil {
				t.Fatalf("run %d: zero-chunk refusal recorded usage %+v", i, capture.usage.Load())
			}
		}
	})
}
