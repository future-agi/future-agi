package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/translation"
)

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

// Client disconnection while waiting for the first translated GenAI chunk must
// not be wrapped as a 502 provider failure, logged as "provider call failed",
// or passed to post-processing as a provider error. Deadline expiry must stay
// 504 and marked tool refusals must stay 400.
func TestGenAITranslatedStreamStartupOutcomes(t *testing.T) {
	gemini, ok := translation.InboundFor("google")
	if !ok {
		t.Fatal("google translator not registered")
	}

	t.Run("client cancellation while chunk channel is open", func(t *testing.T) {
		logged := captureErrorLogs(t, "provider call failed")
		synctest.Test(t, func(t *testing.T) {
			capture := &capturePlugin{}
			h := &Handlers{engine: pipeline.NewEngine(capture)}
			p := &reconciliationProvider{id: "p"}

			ctx, cancel := context.WithTimeout(t.Context(), time.Second)
			defer cancel()
			time.AfterFunc(time.Millisecond, cancel)

			chunks := make(chan models.StreamChunk)
			errs := make(chan error)
			p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
				return chunks, errs
			}

			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Provider = "p"
			rc.Model = "m"
			rc.IsStream = true
			rc.RequestHeaders = http.Header{}
			w := httptest.NewRecorder()
			w.Code = 0 // Distinguish untouched response from a written status.
			h.handleGenAIStreamViaCanonical(ctx, w, rc, p, gemini, &models.ChatCompletionRequest{Model: "m", Stream: true})

			if len(rc.Errors) != 0 {
				t.Errorf("client disconnect recorded provider errors on rc: %v", rc.Errors)
			}
			if w.Code != 0 || w.Body.Len() != 0 || w.Flushed {
				t.Errorf("client disconnect wrote response: code=%d flushed=%v body=%q", w.Code, w.Flushed, w.Body.String())
			}
			if capture.runs.Load() != 1 || capture.status.Load() != http.StatusOK {
				t.Errorf("post-plugins: runs=%d status=%d, want 1 run with no error status", capture.runs.Load(), capture.status.Load())
			}
		})
		if entries := logged("provider call failed"); len(entries) != 0 {
			t.Errorf("client disconnect logged provider call failed: %v", entries)
		}
	})

	t.Run("request deadline while chunk channel is open maps to 504", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			capture := &capturePlugin{}
			h := &Handlers{engine: pipeline.NewEngine(capture)}
			p := &reconciliationProvider{id: "p"}

			ctx, cancel := context.WithTimeout(t.Context(), time.Second)
			defer cancel()
			chunks := make(chan models.StreamChunk)
			errs := make(chan error)
			p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
				return chunks, errs
			}

			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Provider = "p"
			rc.Model = "m"
			rc.IsStream = true
			rc.RequestHeaders = http.Header{}
			w := httptest.NewRecorder()
			h.handleGenAIStreamViaCanonical(ctx, w, rc, p, gemini, &models.ChatCompletionRequest{Model: "m", Stream: true})

			if w.Code != http.StatusGatewayTimeout {
				t.Fatalf("deadline status = %d, want 504 (body: %s)", w.Code, w.Body.String())
			}
			var apiErr *models.APIError
			if len(rc.Errors) == 0 || !errors.As(rc.Errors[len(rc.Errors)-1], &apiErr) || apiErr.Status != http.StatusGatewayTimeout {
				t.Errorf("rc.Errors = %v, want 504 gateway timeout", rc.Errors)
			}
		})
	})

	t.Run("marked tool refusal stays 400", func(t *testing.T) {
		capture := &capturePlugin{}
		h, p := reconciliationHandler(t)
		h.engine = pipeline.NewEngine(capture)
		p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
			chunks := make(chan models.StreamChunk)
			errs := make(chan error, 1)
			errs <- models.ErrToolRefusal("invalid_tool_choice", "unsupported tool_choice")
			close(errs)
			close(chunks)
			return chunks, errs
		}

		rc := reconciliationRC(t)
		rc.IsStream = true
		w := httptest.NewRecorder()
		h.handleGenAIStreamViaCanonical(context.Background(), w, rc, p, gemini, &models.ChatCompletionRequest{Model: "m", Stream: true})

		if w.Code != http.StatusBadRequest {
			t.Fatalf("refusal status = %d, want 400 (body: %s)", w.Code, w.Body.String())
		}
		var apiErr *models.APIError
		if len(rc.Errors) == 0 || !errors.As(rc.Errors[len(rc.Errors)-1], &apiErr) || !apiErr.IsToolRefusal() {
			t.Errorf("rc.Errors = %v, want marked tool refusal", rc.Errors)
		}
	})
}
