package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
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

func TestStreamStartupRelaysSavedProviderError(t *testing.T) {
	for _, route := range []string{"/v1/completions", "/v1/messages", "/v1/chat/completions"} {
		t.Run(route, func(t *testing.T) {
			h, p := reconciliationHandler(t)
			rc := reconciliationRC(t)
			rc.Request.Stream, rc.IsStream = true, true
			chunks := make(chan models.StreamChunk, 1)
			errs := make(chan error, 1)
			failure := models.ErrUpstreamProvider(0, "stream interrupted")
			chunks <- firstTestChunk()
			errs <- failure
			close(errs)
			close(chunks)
			p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
				return chunks, errs
			}
			w := &startupErrorRecorder{ResponseRecorder: httptest.NewRecorder(), original: errs, queued: -1}
			switch route {
			case "/v1/chat/completions":
				h.handleStream(t.Context(), w, rc, p, nil)
			case "/v1/completions":
				h.handleCompletionStream(t.Context(), w, rc, p)
			case "/v1/messages":
				anthropic, ok := translation.InboundFor("anthropic")
				if !ok {
					t.Fatal("anthropic translator not registered")
				}
				h.handleAnthropicStreamViaCanonical(t.Context(), w, rc, p, anthropic, rc.Request)
			}
			body := w.Body.String()
			content, failureAt := strings.Index(body, "partial"), strings.Index(body, `"error"`)
			if w.Code != http.StatusOK || w.queued != 0 || p.calls != 1 || content < 0 || failureAt <= content ||
				strings.Contains(body, "[DONE]") || strings.Contains(body, "message_stop") ||
				len(rc.Errors) != 1 || (!errors.Is(rc.Errors[0], failure) && rc.Errors[0].Error() != failure.Error()) {
				t.Fatalf("status=%d queued=%d calls=%d errors=%v body=%s", w.Code, w.queued, p.calls, rc.Errors, body)
			}
		})
	}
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

func TestWaitForFirstStreamChunkWithErrChSkipsEmptyAckOnQueuedError(t *testing.T) {
	retryable := models.ErrTooManyRequests("primary rate limit")
	for i := range 20 {
		chunks := make(chan models.StreamChunk, 1)
		errs := make(chan error, 1)
		chunks <- models.StreamChunk{Acknowledgement: true}
		errs <- retryable
		close(errs)
		close(chunks)
		first, _, err := waitForFirstStreamChunkWithErrCh(t.Context(), chunks, errs)
		if first != nil || err != retryable {
			t.Fatalf("iter %d: got first=%+v err=%v, want nil and %v", i, first, err, retryable)
		}
	}
}

func TestChatStreamQueuedStartupErrorFailsOverBeforeHeaders(t *testing.T) {
	h, _ := newStreamingFailoverHandler(t, "https://first.invalid", "https://second.invalid")
	first := &reconciliationProvider{id: "first", stream: func(context.Context) (<-chan models.StreamChunk, <-chan error) {
		chunks, errs := make(chan models.StreamChunk, 1), make(chan error, 1)
		chunks <- firstTestChunk()
		errs <- models.ErrTooManyRequests("primary rate limit")
		close(errs)
		close(chunks)
		return chunks, errs
	}}
	second := &reconciliationProvider{id: "second", stream: func(context.Context) (<-chan models.StreamChunk, <-chan error) {
		chunks := make(chan models.StreamChunk, 1)
		text := "ok"
		chunks <- models.StreamChunk{ID: "backup-chunk", Model: "gpt-4o", Choices: []models.StreamChoice{{Index: 0, Delta: models.Delta{Role: "assistant", Content: &text}}}}
		close(chunks)
		return chunks, nil
	}}
	h.registry.RegisterProvider("first", first, nil)
	h.registry.RegisterProvider("second", second, nil)
	rc := reconciliationRC(t)
	rc.Model, rc.Request.Model, rc.Provider = "gpt-4o", "gpt-4o", "first"
	rc.Request.Stream, rc.IsStream = true, true
	w := httptest.NewRecorder()
	h.handleStream(t.Context(), w, rc, first, nil)
	body := w.Body.String()
	if first.calls != 1 || second.calls != 1 || w.Code != http.StatusOK || w.Header().Get("x-agentcc-provider") != "second" ||
		!strings.Contains(body, "backup-chunk") || !strings.Contains(body, "[DONE]") || strings.Contains(body, "partial") {
		t.Fatalf("calls=%d/%d status=%d headers=%v body=%s", first.calls, second.calls, w.Code, w.Header(), body)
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

	t.Run("provider cancellation with a live request maps to 502", func(t *testing.T) {
		h, p := reconciliationHandler(t)
		p.stream = func(context.Context) (<-chan models.StreamChunk, <-chan error) {
			chunks, errs := make(chan models.StreamChunk), make(chan error, 1)
			errs <- context.Canceled
			close(errs)
			close(chunks)
			return chunks, errs
		}
		rc := reconciliationRC(t)
		rc.Request.Stream, rc.IsStream = true, true
		w := httptest.NewRecorder()
		h.handleGenAIStreamViaCanonical(t.Context(), w, rc, p, gemini, rc.Request)
		if w.Code != http.StatusBadGateway || len(rc.Errors) != 1 || !json.Valid(w.Body.Bytes()) {
			t.Fatalf("status=%d errors=%v body=%s", w.Code, rc.Errors, w.Body.String())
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
