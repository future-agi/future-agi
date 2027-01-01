package server

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type stubRoundTripFunc func(*http.Request) (*http.Response, error)

func (f stubRoundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

type timedServerFrame struct {
	delay time.Duration
	raw   string
}

// disableStreamingUsherForSynctest disables the process-wide streaming usher
// goroutine for the duration of t so synctest bubbles never hand bubbled
// channels to an outside-bubble usher goroutine.
func disableStreamingUsherForSynctest(t *testing.T) {
	t.Helper()
	t.Cleanup(streaming.DisableLineForTest())
}

func newSynctestAnthropicHandlers(
	t *testing.T,
	clientTimeout, defaultTimeout, maxTimeout time.Duration,
	modelTimeouts map[string]time.Duration,
	rt http.RoundTripper,
) *Handlers {
	t.Helper()
	cfg := routingFixtureConfig()
	cfg.Server.DefaultRequestTimeout = defaultTimeout
	cfg.Server.MaxRequestTimeout = maxTimeout
	cfg.Routing.ModelTimeouts = modelTimeouts

	p, err := anthropic.New("anthropic", config.ProviderConfig{
		BaseURL:        "https://api.anthropic.test",
		APIKey:         "test-key",
		APIFormat:      "anthropic",
		Models:         []string{"claude-sonnet-5-5"},
		DefaultTimeout: clientTimeout,
		MaxConcurrent:  10,
	})
	if err != nil {
		t.Fatalf("anthropic.New: %v", err)
	}
	p.Through(rt, admission.New("anthropic", 10, time.Second))
	t.Cleanup(func() { _ = p.Close() })

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("providers.NewRegistry: %v", err)
	}
	t.Cleanup(func() { _ = registry.Close() })
	registry.RegisterProvider("anthropic", p, []string{"claude-sonnet-5-5"})

	disableStreamingUsherForSynctest(t)

	hm := routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil))
	return NewHandlers(registry, pipeline.NewEngine(), 1<<20, defaultTimeout, maxTimeout,
		nil, nil, nil, hm, modelTimeouts, nil, nil, nil, config.StreamingGuardrailConfig{}, testModelDBPtr(), nil, nil, nil)
}

func anthropicPipeResponse(req *http.Request, headerDelay time.Duration, frames []timedServerFrame, holdOpen bool) (*http.Response, error) {
	if headerDelay > 0 {
		timer := time.NewTimer(headerDelay)
		select {
		case <-req.Context().Done():
			timer.Stop()
			return nil, req.Context().Err()
		case <-timer.C:
		}
	}
	pr, pw := io.Pipe()
	go func() {
		defer pw.Close()
		for _, f := range frames {
			if f.delay > 0 {
				timer := time.NewTimer(f.delay)
				select {
				case <-req.Context().Done():
					timer.Stop()
					_ = pw.CloseWithError(req.Context().Err())
					return
				case <-timer.C:
				}
			}
			if _, err := io.WriteString(pw, f.raw); err != nil {
				return
			}
		}
		if holdOpen {
			<-req.Context().Done()
			_ = pw.CloseWithError(req.Context().Err())
		}
	}()
	return &http.Response{
		StatusCode: http.StatusOK,
		Header:     http.Header{"Content-Type": []string{"text/event-stream"}},
		Body:       pr,
		Request:    req,
	}, nil
}

func TestStreamHonorsExplicitModelTimeoutAboveClientDefault(t *testing.T) {
	const (
		clientLimit = time.Minute
		explicit    = 4 * time.Minute
		ceiling     = 5 * time.Minute
		headerDelay = 2 * time.Minute
	)
	okFrames := []timedServerFrame{
		{0, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_r2a\",\"model\":\"claude-sonnet-5-5\",\"usage\":{\"input_tokens\":5}}}\n\n"},
		{0, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"ok\"}}\n\n"},
		{0, "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":2}}\n\n"},
		{0, "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"},
	}

	t.Run("model_timeouts raises stream ceiling above shorter provider client timeout", func(t *testing.T) {
		h := newSynctestAnthropicHandlers(t, clientLimit, time.Minute, ceiling, map[string]time.Duration{"claude-sonnet-5-5": explicit},
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				return anthropicPipeResponse(r, headerDelay, okFrames, false)
			}))
		synctest.Test(t, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"hi"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "ok") || !strings.Contains(w.Body.String(), "[DONE]") {
				t.Fatalf("status=%d body=%s; want 200 with ok and [DONE]", w.Code, w.Body.String())
			}
		})
	})

	t.Run("x-agentcc-timeout header raises stream ceiling above shorter provider client timeout", func(t *testing.T) {
		h := newSynctestAnthropicHandlers(t, clientLimit, time.Minute, ceiling, nil,
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				return anthropicPipeResponse(r, headerDelay, okFrames, false)
			}))
		synctest.Test(t, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"hi"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			req.Header.Set("x-agentcc-timeout", explicit.String())
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "ok") || !strings.Contains(w.Body.String(), "[DONE]") {
				t.Fatalf("status=%d body=%s; want 200 with ok and [DONE]", w.Code, w.Body.String())
			}
		})
	})

	t.Run("without explicit timeout shorter provider client timeout still bounds stream", func(t *testing.T) {
		h := newSynctestAnthropicHandlers(t, clientLimit, explicit, ceiling, nil,
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				return anthropicPipeResponse(r, headerDelay, okFrames, false)
			}))
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"hi"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusGatewayTimeout {
				t.Fatalf("status=%d body=%s; want 504 at provider clientTimeout", w.Code, w.Body.String())
			}
			if took := time.Since(began); took != clientLimit {
				t.Errorf("elapsed=%v, want %v", took, clientLimit)
			}
		})
	})

	t.Run("non-streaming request keeps explicit http.Client.Timeout", func(t *testing.T) {
		h := newSynctestAnthropicHandlers(t, clientLimit, time.Minute, ceiling, map[string]time.Duration{"claude-sonnet-5-5": explicit},
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				timer := time.NewTimer(headerDelay)
				select {
				case <-r.Context().Done():
					timer.Stop()
					return nil, r.Context().Err()
				case <-timer.C:
				}
				return &http.Response{
					StatusCode: http.StatusOK,
					Header:     http.Header{"Content-Type": []string{"application/json"}},
					Body:       io.NopCloser(strings.NewReader(`{"id":"msg_ns","type":"message","role":"assistant","model":"claude-sonnet-5-5","content":[{"type":"text","text":"late"}],"stop_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":2}}`)),
					Request:    r,
				}, nil
			}))
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":false,"messages":[{"role":"user","content":"hi"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusGatewayTimeout {
				t.Fatalf("status=%d body=%s; want 504 from non-stream http.Client.Timeout", w.Code, w.Body.String())
			}
			if took := time.Since(began); took != clientLimit {
				t.Errorf("elapsed=%v, want %v", took, clientLimit)
			}
		})
	})
}

func TestAnthropicThinkingStreamOutlivesModelTimeout(t *testing.T) {
	const (
		modelLimit = time.Minute
		ceiling    = 5 * time.Minute
	)

	t.Run("active thinking_delta and signature_delta outlive model_timeouts", func(t *testing.T) {
		frames := []timedServerFrame{
			{0, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_think\",\"model\":\"claude-sonnet-5-5\",\"usage\":{\"input_tokens\":5}}}\n\n"},
			{10 * time.Second, "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"thinking\",\"thinking\":\"\"}}\n\n"},
			{30 * time.Second, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"step 1\"}}\n\n"},
			{30 * time.Second, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"step 2\"}}\n\n"},
			{30 * time.Second, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"step 3\"}}\n\n"},
			{30 * time.Second, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"signature_delta\",\"signature\":\"sig-1\"}}\n\n"},
			{20 * time.Second, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"text_delta\",\"text\":\"the answer\"}}\n\n"},
			{0, "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":10}}\n\n"},
			{0, "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"},
		}
		h := newSynctestAnthropicHandlers(t, ceiling, ceiling, ceiling, map[string]time.Duration{"claude-sonnet-5-5": modelLimit},
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				return anthropicPipeResponse(r, 0, frames, false)
			}))
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"think hard"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "the answer") || !strings.Contains(w.Body.String(), "[DONE]") {
				t.Fatalf("status=%d elapsed=%v body=%s; want 200 with the answer", w.Code, time.Since(began), w.Body.String())
			}
			if took := time.Since(began); took < 2*modelLimit {
				t.Errorf("elapsed=%v, want >= %v", took, 2*modelLimit)
			}
		})
	})

	t.Run("message_start plus ping only still times out at model_timeouts", func(t *testing.T) {
		h := newSynctestAnthropicHandlers(t, ceiling, ceiling, ceiling, map[string]time.Duration{"claude-sonnet-5-5": modelLimit},
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				pr, pw := io.Pipe()
				go func() {
					defer pw.Close()
					_, _ = io.WriteString(pw, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_ping\",\"model\":\"claude-sonnet-5-5\"}}\n\n")
					for {
						timer := time.NewTimer(20 * time.Second)
						select {
						case <-r.Context().Done():
							timer.Stop()
							_ = pw.CloseWithError(r.Context().Err())
							return
						case <-timer.C:
						}
						if _, err := io.WriteString(pw, "event: ping\ndata: {\"type\":\"ping\"}\n\n"); err != nil {
							return
						}
					}
				}()
				return &http.Response{
					StatusCode: http.StatusOK,
					Header:     http.Header{"Content-Type": []string{"text/event-stream"}},
					Body:       pr,
					Request:    r,
				}, nil
			}))
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"hi"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusGatewayTimeout {
				t.Fatalf("status=%d body=%s; want 504 on ping-only stream", w.Code, w.Body.String())
			}
			if took := time.Since(began); took != modelLimit {
				t.Errorf("elapsed=%v, want %v", took, modelLimit)
			}
		})
	})
}

func TestWaitForStreamStartHonorsStartedThinkingStream(t *testing.T) {
	const modelLimit = time.Minute

	t.Run("continues past begin deadline once live stream has started thinking", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			hard, cancelHard := context.WithTimeout(context.Background(), 5*modelLimit)
			defer cancelHard()
			live, cancelLive := models.WithStreamLimit(hard, modelLimit)
			defer cancelLive()
			begin, cancelBegin := context.WithTimeout(live, modelLimit)
			defer cancelBegin()

			chunks := make(chan models.StreamChunk, 4)
			errs := make(chan error, 1)
			go func() {
				defer close(chunks)
				defer close(errs)
				// Role chunk arrives immediately (not output yet).
				chunks <- models.StreamChunk{ID: "c1", Choices: []models.StreamChoice{{Delta: models.Delta{Role: "assistant"}}}}
				// Model starts thinking at t=10s and emits thinking activity past begin 1m deadline.
				time.Sleep(10 * time.Second)
				models.StreamStarted(live)
				for range 3 {
					time.Sleep(30 * time.Second)
					models.StreamActivity(live)
				}
				ans := "thought complete"
				chunks <- models.StreamChunk{ID: "c1", Choices: []models.StreamChoice{{Delta: models.Delta{Content: &ans}}}}
			}()

			began := time.Now()
			first, _, longer, err := waitForStreamStart(begin, live, began, chunks, errs, false)
			if err != nil {
				t.Fatalf("waitForStreamStart err = %v after %v, want nil", err, time.Since(began))
			}
			if !longer {
				t.Errorf("longer = false, want true (past begin deadline)")
			}
			if first == nil || len(first.Choices) == 0 || first.Choices[0].Delta.Content == nil || *first.Choices[0].Delta.Content != "thought complete" {
				t.Fatalf("unexpected first chunk: %+v", first)
			}
		})
	})

	t.Run("still cuts at begin deadline when live stream has not started", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			hard, cancelHard := context.WithTimeout(context.Background(), 5*modelLimit)
			defer cancelHard()
			live, cancelLive := models.WithStreamLimit(hard, 5*modelLimit)
			defer cancelLive()
			begin, cancelBegin := context.WithTimeout(live, modelLimit)
			defer cancelBegin()

			chunks := make(chan models.StreamChunk, 4)
			errs := make(chan error, 1)
			began := time.Now()
			_, _, _, err := waitForStreamStart(begin, live, began, chunks, errs, false)
			if err != context.DeadlineExceeded {
				t.Fatalf("err = %v, want context.DeadlineExceeded", err)
			}
			if took := time.Since(began); took != modelLimit {
				t.Errorf("elapsed = %v, want %v", took, modelLimit)
			}
		})
	})
}

func TestWaitForStreamStartLiveEndsBeforeSiblingBegin(t *testing.T) {
	t.Run("live deadline expires before sibling begin propagates returns DeadlineExceeded and preserves metadata usage", func(t *testing.T) {
		begin, cancelBegin := context.WithTimeout(context.Background(), time.Minute)
		defer cancelBegin()
		live, cancelLive := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
		defer cancelLive()

		chunks := make(chan models.StreamChunk, 2)
		errs := make(chan error, 1)
		chunks <- models.StreamChunk{
			ID:      "msg_meta",
			Choices: []models.StreamChoice{{Delta: models.Delta{Role: "assistant"}}},
			Usage:   &models.Usage{PromptTokens: 7},
		}
		close(chunks)
		close(errs)

		got, _, _, err := waitForStreamStart(begin, live, time.Now(), chunks, errs, false)
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("err = %v, want context.DeadlineExceeded (not 502)", err)
		}
		if got == nil || got.Usage == nil || got.Usage.PromptTokens != 7 {
			t.Fatalf("got usage = %+v, want PromptTokens=7 preserved", got)
		}
	})

	t.Run("live deadline expires while chunks stays open returns DeadlineExceeded via live.Done", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			begin, cancelBegin := context.WithTimeout(context.Background(), 2*time.Minute)
			defer cancelBegin()
			live, cancelLive := context.WithTimeout(context.Background(), 30*time.Second)
			defer cancelLive()

			chunks := make(chan models.StreamChunk, 1)
			errs := make(chan error, 1)
			began := time.Now()
			_, _, _, err := waitForStreamStart(begin, live, began, chunks, errs, false)
			if !errors.Is(err, context.DeadlineExceeded) {
				t.Fatalf("err = %v, want context.DeadlineExceeded", err)
			}
			if took := time.Since(began); took != 30*time.Second {
				t.Errorf("elapsed = %v, want 30s", took)
			}
		})
	})

	t.Run("live client cancel before sibling begin propagates returns Canceled instead of 502", func(t *testing.T) {
		begin, cancelBegin := context.WithTimeout(context.Background(), time.Minute)
		defer cancelBegin()
		live, cancelLive := context.WithCancel(context.Background())
		cancelLive()

		chunks := make(chan models.StreamChunk)
		errs := make(chan error, 1)
		close(chunks)
		close(errs)

		_, _, _, err := waitForStreamStart(begin, live, time.Now(), chunks, errs, false)
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("err = %v, want context.Canceled (not 502)", err)
		}
	})

	t.Run("live deadline expires with buffered provider 429 preserves 429", func(t *testing.T) {
		begin, cancelBegin := context.WithTimeout(context.Background(), time.Minute)
		defer cancelBegin()
		live, cancelLive := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
		defer cancelLive()

		chunks := make(chan models.StreamChunk)
		errs := make(chan error, 1)
		errs <- &models.APIError{
			Status:         http.StatusTooManyRequests,
			Type:           models.ErrTypeRateLimit,
			Code:           "rate_limit_exceeded",
			Message:        "upstream rate limited",
			ProviderStatus: http.StatusTooManyRequests,
		}
		close(chunks)
		close(errs)

		_, _, _, err := waitForStreamStart(begin, live, time.Now(), chunks, errs, false)
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) || apiErr.Status != http.StatusTooManyRequests {
			t.Fatalf("err = %v, want preserved 429 APIError", err)
		}
	})

	t.Run("live deadline expires with buffered real output still starts stream", func(t *testing.T) {
		begin, cancelBegin := context.WithTimeout(context.Background(), time.Minute)
		defer cancelBegin()
		live, cancelLive := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
		defer cancelLive()

		chunks := make(chan models.StreamChunk, 1)
		errs := make(chan error, 1)
		text := "hello"
		chunks <- models.StreamChunk{
			ID:      "msg_ok",
			Choices: []models.StreamChoice{{Delta: models.Delta{Content: &text}}},
		}
		close(chunks)
		close(errs)

		got, _, _, err := waitForStreamStart(begin, live, time.Now(), chunks, errs, false)
		if err != nil {
			t.Fatalf("err = %v, want nil (buffered output must win)", err)
		}
		if got == nil || len(got.Choices) == 0 || got.Choices[0].Delta.Content == nil || *got.Choices[0].Delta.Content != "hello" {
			t.Fatalf("unexpected chunk: %+v", got)
		}
	})

	t.Run("premature upstream EOF while begin and live are still active still returns 502", func(t *testing.T) {
		begin, cancelBegin := context.WithTimeout(context.Background(), time.Minute)
		defer cancelBegin()
		live, cancelLive := context.WithTimeout(context.Background(), time.Minute)
		defer cancelLive()

		chunks := make(chan models.StreamChunk)
		errs := make(chan error, 1)
		close(chunks)
		close(errs)

		_, _, _, err := waitForStreamStart(begin, live, time.Now(), chunks, errs, false)
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) || apiErr.Status != http.StatusBadGateway || !strings.Contains(apiErr.Message, "upstream stream closed before model output") {
			t.Fatalf("err = %v, want 502 upstream stream closed before model output", err)
		}
	})
}

func newSynctestAnthropicFallbackHandlers(
	t *testing.T,
	primaryClientTimeout, fallbackClientTimeout, defaultTimeout, maxTimeout time.Duration,
	modelTimeouts map[string]time.Duration,
	primaryRT, fallbackRT http.RoundTripper,
) *Handlers {
	t.Helper()
	const (
		primaryModel  = "claude-sonnet-5-5"
		fallbackModel = "claude-haiku-5-5"
	)
	cfg := routingFixtureConfig()
	cfg.Server.DefaultRequestTimeout = defaultTimeout
	cfg.Server.MaxRequestTimeout = maxTimeout
	cfg.Routing.ModelTimeouts = modelTimeouts

	p1, err := anthropic.New("anthropic-primary", config.ProviderConfig{
		BaseURL:        "https://primary.anthropic.test",
		APIKey:         "test-key-1",
		APIFormat:      "anthropic",
		Models:         []string{primaryModel},
		DefaultTimeout: primaryClientTimeout,
		MaxConcurrent:  10,
	})
	if err != nil {
		t.Fatalf("anthropic.New primary: %v", err)
	}
	p1.Through(primaryRT, admission.New("anthropic-primary", 10, time.Second))
	t.Cleanup(func() { _ = p1.Close() })

	p2, err := anthropic.New("anthropic-fallback", config.ProviderConfig{
		BaseURL:        "https://fallback.anthropic.test",
		APIKey:         "test-key-2",
		APIFormat:      "anthropic",
		Models:         []string{fallbackModel},
		DefaultTimeout: fallbackClientTimeout,
		MaxConcurrent:  10,
	})
	if err != nil {
		t.Fatalf("anthropic.New fallback: %v", err)
	}
	p2.Through(fallbackRT, admission.New("anthropic-fallback", 10, time.Second))
	t.Cleanup(func() { _ = p2.Close() })

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("providers.NewRegistry: %v", err)
	}
	t.Cleanup(func() { _ = registry.Close() })
	registry.RegisterProvider("anthropic-primary", p1, []string{primaryModel})
	registry.RegisterProvider("anthropic-fallback", p2, []string{fallbackModel})

	disableStreamingUsherForSynctest(t)

	cbReg := routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)
	hm := routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), cbReg)
	fo := routing.NewFailover(config.FailoverConfig{
		Enabled:       true,
		MaxAttempts:   1,
		OnTimeout:     true,
		OnStatusCodes: []int{502, 503, 504},
	}, registry.Router(), nil, cbReg)
	mf := routing.NewModelFallbacks(map[string][]string{
		primaryModel: {fallbackModel},
	})
	return NewHandlers(registry, pipeline.NewEngine(), 1<<20, defaultTimeout, maxTimeout,
		fo, mf, nil, hm, modelTimeouts, nil, nil, nil, config.StreamingGuardrailConfig{}, testModelDBPtr(), nil, nil, nil)
}

func TestAnthropicThinkingStallFailsOver(t *testing.T) {
	const (
		modelLimit   = time.Minute
		requestLimit = 5 * time.Minute
		thinkStart   = 10 * time.Second
	)
	fallbackFrames := func(text string) []timedServerFrame {
		return []timedServerFrame{
			{0, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_fb\",\"model\":\"claude-haiku-5-5\",\"usage\":{\"input_tokens\":5}}}\n\n"},
			{0, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"" + text + "\"}}\n\n"},
			{0, "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":3}}\n\n"},
			{0, "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"},
		}
	}

	t.Run("thinking starts then total silence cuts at lastActivity+modelTimeout and fallback answers", func(t *testing.T) {
		var primaryCalls, fallbackCalls atomic.Int32
		primaryFrames := []timedServerFrame{
			{0, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_p1\",\"model\":\"claude-sonnet-5-5\",\"usage\":{\"input_tokens\":5}}}\n\n"},
			{thinkStart, "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"thinking\",\"thinking\":\"\"}}\n\n"},
		}
		h := newSynctestAnthropicFallbackHandlers(t, requestLimit, requestLimit, requestLimit, requestLimit,
			map[string]time.Duration{"claude-sonnet-5-5": modelLimit},
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				primaryCalls.Add(1)
				return anthropicPipeResponse(r, 0, primaryFrames, true)
			}),
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				fallbackCalls.Add(1)
				return anthropicPipeResponse(r, 0, fallbackFrames("fallback after silence"), false)
			}),
		)
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), requestLimit)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"think"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "fallback after silence") || !strings.Contains(w.Body.String(), "[DONE]") {
				t.Fatalf("status=%d elapsed=%v body=%s; want 200 with fallback after silence", w.Code, time.Since(began), w.Body.String())
			}
			if want := thinkStart + modelLimit; time.Since(began) != want {
				t.Errorf("elapsed=%v, want %v", time.Since(began), want)
			}
			if primaryCalls.Load() != 1 || fallbackCalls.Load() != 1 {
				t.Errorf("calls primary=%d fallback=%d, want 1 and 1", primaryCalls.Load(), fallbackCalls.Load())
			}
		})
	})

	t.Run("thinking starts then ping-only SSE cuts at lastActivity+modelTimeout and fallback answers", func(t *testing.T) {
		var primaryCalls, fallbackCalls atomic.Int32
		h := newSynctestAnthropicFallbackHandlers(t, requestLimit, requestLimit, requestLimit, requestLimit,
			map[string]time.Duration{"claude-sonnet-5-5": modelLimit},
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				primaryCalls.Add(1)
				pr, pw := io.Pipe()
				go func() {
					defer pw.Close()
					_, _ = io.WriteString(pw, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_p2\",\"model\":\"claude-sonnet-5-5\"}}\n\n")
					timer := time.NewTimer(thinkStart)
					select {
					case <-r.Context().Done():
						timer.Stop()
						_ = pw.CloseWithError(r.Context().Err())
						return
					case <-timer.C:
					}
					if _, err := io.WriteString(pw, "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"thinking\",\"thinking\":\"\"}}\n\n"); err != nil {
						return
					}
					for {
						pt := time.NewTimer(20 * time.Second)
						select {
						case <-r.Context().Done():
							pt.Stop()
							_ = pw.CloseWithError(r.Context().Err())
							return
						case <-pt.C:
						}
						if _, err := io.WriteString(pw, "event: ping\ndata: {\"type\":\"ping\"}\n\n"); err != nil {
							return
						}
					}
				}()
				return &http.Response{
					StatusCode: http.StatusOK,
					Header:     http.Header{"Content-Type": []string{"text/event-stream"}},
					Body:       pr,
					Request:    r,
				}, nil
			}),
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				fallbackCalls.Add(1)
				return anthropicPipeResponse(r, 0, fallbackFrames("fallback after pings"), false)
			}),
		)
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), requestLimit)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"think"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "fallback after pings") || !strings.Contains(w.Body.String(), "[DONE]") {
				t.Fatalf("status=%d elapsed=%v body=%s; want 200 with fallback after pings", w.Code, time.Since(began), w.Body.String())
			}
			if want := thinkStart + modelLimit; time.Since(began) != want {
				t.Errorf("elapsed=%v, want %v", time.Since(began), want)
			}
			if primaryCalls.Load() != 1 || fallbackCalls.Load() != 1 {
				t.Errorf("calls primary=%d fallback=%d, want 1 and 1", primaryCalls.Load(), fallbackCalls.Load())
			}
		})
	})

	t.Run("continuous thinking_delta past modelTimeout completes on primary without fallback", func(t *testing.T) {
		var primaryCalls, fallbackCalls atomic.Int32
		primaryFrames := []timedServerFrame{
			{0, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_p3\",\"model\":\"claude-sonnet-5-5\",\"usage\":{\"input_tokens\":5}}}\n\n"},
			{thinkStart, "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"thinking\",\"thinking\":\"\"}}\n\n"},
			{30 * time.Second, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"step 1\"}}\n\n"},
			{30 * time.Second, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"step 2\"}}\n\n"},
			{30 * time.Second, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"step 3\"}}\n\n"},
			{30 * time.Second, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"signature_delta\",\"signature\":\"sig-1\"}}\n\n"},
			{20 * time.Second, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"text_delta\",\"text\":\"primary thought complete\"}}\n\n"},
			{0, "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":8}}\n\n"},
			{0, "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"},
		}
		h := newSynctestAnthropicFallbackHandlers(t, requestLimit, requestLimit, requestLimit, requestLimit,
			map[string]time.Duration{"claude-sonnet-5-5": modelLimit},
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				primaryCalls.Add(1)
				return anthropicPipeResponse(r, 0, primaryFrames, false)
			}),
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				fallbackCalls.Add(1)
				return anthropicPipeResponse(r, 0, fallbackFrames("unexpected fallback"), false)
			}),
		)
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), requestLimit)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"think deep"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "primary thought complete") || !strings.Contains(w.Body.String(), "[DONE]") {
				t.Fatalf("status=%d elapsed=%v body=%s; want 200 with primary thought complete", w.Code, time.Since(began), w.Body.String())
			}
			if took := time.Since(began); took < 2*modelLimit {
				t.Errorf("elapsed=%v, want >= %v", took, 2*modelLimit)
			}
			if primaryCalls.Load() != 1 || fallbackCalls.Load() != 0 {
				t.Errorf("calls primary=%d fallback=%d, want 1 and 0", primaryCalls.Load(), fallbackCalls.Load())
			}
		})
	})
}

func TestFallbackDoesNotInheritPrimaryModelTimeout(t *testing.T) {
	const (
		clientLimit     = time.Minute
		primaryExplicit = 4 * time.Minute
		ceiling         = 5 * time.Minute
		fallbackDelay   = 2 * time.Minute
	)
	var primaryCalls, fallbackCalls atomic.Int32
	var primarySawExplicit, fallbackSawExplicit atomic.Bool
	var fallbackCtxTimedOut atomic.Bool
	var fallbackElapsedNs atomic.Int64
	fallbackFrames := []timedServerFrame{
		{0, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_fb\",\"model\":\"claude-haiku-5-5\",\"usage\":{\"input_tokens\":5}}}\n\n"},
		{0, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"late fallback\"}}\n\n"},
		{0, "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":2}}\n\n"},
		{0, "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"},
	}
	h := newSynctestAnthropicFallbackHandlers(t, clientLimit, clientLimit, clientLimit, ceiling,
		map[string]time.Duration{"claude-sonnet-5-5": primaryExplicit},
		stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
			primaryCalls.Add(1)
			if d, ok := models.ExplicitTimeout(r.Context()); ok && d == primaryExplicit {
				primarySawExplicit.Store(true)
			}
			return &http.Response{
				StatusCode: http.StatusServiceUnavailable,
				Header:     http.Header{"Content-Type": []string{"application/json"}},
				Body:       io.NopCloser(strings.NewReader(`{"type":"error","error":{"type":"overloaded_error","message":"busy"}}`)),
				Request:    r,
			}, nil
		}),
		stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
			fallbackCalls.Add(1)
			if _, ok := models.ExplicitTimeout(r.Context()); ok {
				fallbackSawExplicit.Store(true)
			}
			fbStart := time.Now()
			resp, err := anthropicPipeResponse(r, fallbackDelay, fallbackFrames, false)
			fallbackElapsedNs.Store(int64(time.Since(fbStart)))
			if err == context.DeadlineExceeded {
				fallbackCtxTimedOut.Store(true)
			}
			return resp, err
		}),
	)
	synctest.Test(t, func(t *testing.T) {
		began := time.Now()
		ctx, cancel := context.WithTimeout(context.Background(), ceiling)
		defer cancel()
		body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"hi"}]}`
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
		w := httptest.NewRecorder()
		h.ChatCompletion(w, req)
		if w.Code == http.StatusOK {
			t.Fatalf("status=%d elapsed=%v body=%s; fallback must not succeed past its clientTimeout by inheriting primary model_timeouts", w.Code, time.Since(began), w.Body.String())
		}
		if !primarySawExplicit.Load() {
			t.Errorf("primary attempt did not receive its explicit model_timeouts=%v", primaryExplicit)
		}
		if fallbackSawExplicit.Load() {
			t.Errorf("fallback attempt unexpectedly inherited primary ExplicitTimeout")
		}
		if !fallbackCtxTimedOut.Load() {
			t.Errorf("fallback attempt did not end with context.DeadlineExceeded at clientTimeout")
		}
		if got := time.Duration(fallbackElapsedNs.Load()); got != clientLimit {
			t.Errorf("fallback elapsed=%v, want %v (clientTimeout)", got, clientLimit)
		}
		if took := time.Since(began); took != clientLimit {
			t.Errorf("total elapsed=%v, want %v (fallback clientTimeout)", took, clientLimit)
		}
		if primaryCalls.Load() != 1 || fallbackCalls.Load() != 1 {
			t.Errorf("calls primary=%d fallback=%d, want 1 and 1", primaryCalls.Load(), fallbackCalls.Load())
		}
	})
}

func TestWaitForStreamStartIdleAndAdapterBounds(t *testing.T) {
	const modelLimit = time.Minute

	t.Run("thinking stall cuts at lastActivity+attemptTimeout while live stays alive", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			hard, cancelHard := context.WithTimeout(context.Background(), 5*modelLimit)
			defer cancelHard()
			live, cancelLive := models.WithStreamLimit(hard, 5*modelLimit)
			defer cancelLive()
			begin, cancelBegin := context.WithTimeout(live, modelLimit)
			defer cancelBegin()

			chunks := make(chan models.StreamChunk, 4)
			errs := make(chan error, 1)
			go func() {
				time.Sleep(10 * time.Second)
				models.StreamStarted(live)
				models.StreamActivity(live)
			}()

			began := time.Now()
			_, _, longer, err := waitForStreamStart(begin, live, began, chunks, errs, false)
			if err != context.DeadlineExceeded {
				t.Fatalf("err = %v, want context.DeadlineExceeded", err)
			}
			if !longer {
				t.Error("longer = false, want true")
			}
			if live.Err() != nil {
				t.Fatalf("live.Err() = %v, want nil so failover can run", live.Err())
			}
			if want := 10*time.Second + modelLimit; time.Since(began) != want {
				t.Errorf("elapsed = %v, want %v", time.Since(began), want)
			}
		})
	})

	t.Run("ping-only StreamWait after thinking still cuts at lastActivity+attemptTimeout while live stays alive", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			hard, cancelHard := context.WithTimeout(context.Background(), 5*modelLimit)
			defer cancelHard()
			live, cancelLive := models.WithStreamLimit(hard, modelLimit)
			defer cancelLive()
			begin, cancelBegin := context.WithTimeout(live, modelLimit)
			defer cancelBegin()

			done := make(chan struct{})
			defer close(done)
			chunks := make(chan models.StreamChunk, 4)
			errs := make(chan error, 1)
			go func() {
				time.Sleep(10 * time.Second)
				models.StreamStarted(live)
				models.StreamActivity(live)
				for {
					timer := time.NewTimer(20 * time.Second)
					select {
					case <-done:
						timer.Stop()
						return
					case <-timer.C:
					}
					models.StreamWait(live)
					models.StreamGot(live, true)
				}
			}()

			began := time.Now()
			_, _, longer, err := waitForStreamStart(begin, live, began, chunks, errs, false)
			if err != context.DeadlineExceeded {
				t.Fatalf("err = %v, want context.DeadlineExceeded", err)
			}
			if !longer {
				t.Error("longer = false, want true")
			}
			if live.Err() != nil {
				t.Fatalf("live.Err() = %v, want nil so failover can run", live.Err())
			}
			if want := 10*time.Second + modelLimit; time.Since(began) != want {
				t.Errorf("elapsed = %v, want %v", time.Since(began), want)
			}
		})
	})

	t.Run("StreamStarted without StreamActivity keeps attempt deadline while live stays alive", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			hard, cancelHard := context.WithTimeout(context.Background(), 5*modelLimit)
			defer cancelHard()
			live, cancelLive := models.WithStreamLimit(hard, 5*modelLimit)
			defer cancelLive()
			begin, cancelBegin := context.WithTimeout(live, modelLimit)
			defer cancelBegin()

			chunks := make(chan models.StreamChunk, 4)
			errs := make(chan error, 1)
			go func() {
				time.Sleep(10 * time.Second)
				models.StreamStarted(live)
			}()

			began := time.Now()
			_, _, _, err := waitForStreamStart(begin, live, began, chunks, errs, false)
			if err != context.DeadlineExceeded {
				t.Fatalf("err = %v, want context.DeadlineExceeded", err)
			}
			if live.Err() != nil {
				t.Fatalf("live.Err() = %v, want nil so failover can run", live.Err())
			}
			if took := time.Since(began); took != modelLimit {
				t.Errorf("elapsed = %v, want %v", took, modelLimit)
			}
		})
	})
}

func TestSingleProviderAnthropicMessagesStreamHonorsModelTimeout(t *testing.T) {
	const (
		clientLimit = 60 * time.Millisecond
		explicit    = 2 * time.Second
		ceiling     = 5 * time.Second
		headerDelay = 180 * time.Millisecond
	)
	frames := []timedServerFrame{
		{0, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_nat\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"usage\":{\"input_tokens\":5}}}\n\n"},
		{0, "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n"},
		{0, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"native ok\"}}\n\n"},
		{0, "event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n"},
		{0, "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":2}}\n\n"},
		{0, "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"},
	}
	var sawExplicit atomic.Int64
	h := newSynctestAnthropicHandlers(t, clientLimit, clientLimit, ceiling, map[string]time.Duration{"claude-sonnet-5-5": explicit},
		stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
			if d, ok := models.ExplicitTimeout(r.Context()); ok {
				sawExplicit.Store(int64(d))
			}
			return anthropicPipeResponse(r, headerDelay, frames, false)
		}))
	ctx, cancel := context.WithTimeout(context.Background(), ceiling)
	defer cancel()
	body := `{"model":"claude-sonnet-5-5","max_tokens":64,"stream":true,"messages":[{"role":"user","content":"hi"}]}`
	req := httptest.NewRequest(http.MethodPost, "/v1/messages", bytes.NewBufferString(body)).WithContext(ctx)
	w := httptest.NewRecorder()
	h.AnthropicMessages(w, req)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "native ok") {
		t.Fatalf("status=%d body=%s; want 200 with native ok", w.Code, w.Body.String())
	}
	if got := time.Duration(sawExplicit.Load()); got != explicit {
		t.Errorf("single-provider /v1/messages saw ExplicitTimeout=%v, want %v", got, explicit)
	}
}

func newSynctestAnthropicMultiAttemptHandlers(
	t *testing.T,
	clientTimeout, defaultTimeout, maxTimeout time.Duration,
	modelTimeouts map[string]time.Duration,
	retryCfg *config.RetryConfig,
	targetRTs []struct {
		id string
		rt http.RoundTripper
	},
) *Handlers {
	t.Helper()
	const model = "claude-sonnet-5-5"
	cfg := routingFixtureConfig()
	cfg.Server.DefaultRequestTimeout = defaultTimeout
	cfg.Server.MaxRequestTimeout = maxTimeout
	cfg.Routing.ModelTimeouts = modelTimeouts
	cfg.Routing.DefaultStrategy = "least-latency"
	targets := make([]config.RoutingTargetConfig, 0, len(targetRTs))
	for i, tr := range targetRTs {
		cfg.Providers[tr.id] = config.ProviderConfig{
			BaseURL:        "https://" + tr.id + ".anthropic.test",
			APIKey:         "test-key-" + tr.id,
			APIFormat:      "anthropic",
			Models:         []string{model},
			DefaultTimeout: clientTimeout,
			MaxConcurrent:  10,
		}
		targets = append(targets, config.RoutingTargetConfig{Provider: tr.id, Priority: i + 1})
	}
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{model: targets}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("providers.NewRegistry: %v", err)
	}
	t.Cleanup(func() { _ = registry.Close() })

	for _, tr := range targetRTs {
		p, ok := registry.GetProvider(tr.id)
		if !ok {
			t.Fatalf("provider %s not found in registry", tr.id)
		}
		ap, ok := p.(*anthropic.Provider)
		if !ok {
			t.Fatalf("provider %s has type %T, want *anthropic.Provider", tr.id, p)
		}
		ap.Through(tr.rt, admission.New(tr.id, 10, time.Second))
	}

	disableStreamingUsherForSynctest(t)

	cbReg := routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)
	hm := routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), cbReg)
	var retryer *routing.Retryer
	if retryCfg != nil {
		retryer = routing.NewRetryer(*retryCfg)
	}
	fo := routing.NewFailover(config.FailoverConfig{
		Enabled:       true,
		MaxAttempts:   len(targetRTs),
		OnTimeout:     true,
		OnStatusCodes: []int{502, 503, 504},
	}, registry.Router(), retryer, cbReg)
	return NewHandlers(registry, pipeline.NewEngine(), 1<<20, defaultTimeout, maxTimeout,
		fo, nil, nil, hm, modelTimeouts, nil, nil, nil, config.StreamingGuardrailConfig{}, testModelDBPtr(), nil, nil, nil)
}

func TestAnthropicThinkingStallEqualLimitsFailsOver(t *testing.T) {
	const (
		limit       = time.Minute
		clientLimit = 2 * time.Minute // Anthropic default client timeout > default_request_timeout
		ceiling     = 5 * time.Minute
		thinkStart  = 10 * time.Second
		retryDelay  = 500 * time.Millisecond
	)
	stallFrames := []timedServerFrame{
		{0, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_stall\",\"model\":\"claude-sonnet-5-5\",\"usage\":{\"input_tokens\":5}}}\n\n"},
		{thinkStart, "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"thinking\",\"thinking\":\"\"}}\n\n"},
	}
	answerFrames := func(model, text string) []timedServerFrame {
		return []timedServerFrame{
			{0, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_ok\",\"model\":\"" + model + "\",\"usage\":{\"input_tokens\":5}}}\n\n"},
			{0, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"" + text + "\"}}\n\n"},
			{0, "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":3}}\n\n"},
			{0, "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"},
		}
	}

	t.Run("model fallback with defaultTimeout == modelLimit", func(t *testing.T) {
		var primaryCalls, fallbackCalls atomic.Int32
		h := newSynctestAnthropicFallbackHandlers(t, clientLimit, clientLimit, limit, ceiling,
			map[string]time.Duration{"claude-sonnet-5-5": limit},
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				primaryCalls.Add(1)
				return anthropicPipeResponse(r, 0, stallFrames, true)
			}),
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				fallbackCalls.Add(1)
				return anthropicPipeResponse(r, 0, answerFrames("claude-haiku-5-5", "fallback after equal-limit silence"), false)
			}),
		)
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"think"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "fallback after equal-limit silence") || !strings.Contains(w.Body.String(), "[DONE]") {
				t.Fatalf("status=%d elapsed=%v body=%s; want 200 with fallback after equal-limit silence", w.Code, time.Since(began), w.Body.String())
			}
			if want := thinkStart + limit; time.Since(began) != want {
				t.Errorf("elapsed=%v, want %v", time.Since(began), want)
			}
			if primaryCalls.Load() != 1 || fallbackCalls.Load() != 1 {
				t.Errorf("calls primary=%d fallback=%d, want 1 and 1", primaryCalls.Load(), fallbackCalls.Load())
			}
		})
	})

	t.Run("provider failover only with equal limits", func(t *testing.T) {
		var p1Calls, p2Calls atomic.Int32
		h := newSynctestAnthropicMultiAttemptHandlers(t, clientLimit, limit, ceiling,
			map[string]time.Duration{"claude-sonnet-5-5": limit},
			nil,
			[]struct {
				id string
				rt http.RoundTripper
			}{
				{
					id: "anthropic-1",
					rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
						p1Calls.Add(1)
						return anthropicPipeResponse(r, 0, stallFrames, true)
					}),
				},
				{
					id: "anthropic-2",
					rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
						p2Calls.Add(1)
						return anthropicPipeResponse(r, 0, answerFrames("claude-sonnet-5-5", "provider failover after equal-limit silence"), false)
					}),
				},
			},
		)
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"think"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "provider failover after equal-limit silence") || !strings.Contains(w.Body.String(), "[DONE]") {
				t.Fatalf("status=%d elapsed=%v body=%s; want 200 with provider failover after equal-limit silence", w.Code, time.Since(began), w.Body.String())
			}
			if want := thinkStart + limit; time.Since(began) != want {
				t.Errorf("elapsed=%v, want %v", time.Since(began), want)
			}
			if p1Calls.Load() != 1 || p2Calls.Load() != 1 {
				t.Errorf("calls p1=%d p2=%d, want 1 and 1", p1Calls.Load(), p2Calls.Load())
			}
		})
	})

	t.Run("same-provider retry with backoff delay and equal limits", func(t *testing.T) {
		var calls atomic.Int32
		const model = "claude-sonnet-5-5"
		cfg := routingFixtureConfig()
		cfg.Server.DefaultRequestTimeout = limit
		cfg.Server.MaxRequestTimeout = ceiling
		cfg.Routing.ModelTimeouts = map[string]time.Duration{model: limit}

		p, err := anthropic.New("anthropic-retry", config.ProviderConfig{
			BaseURL:        "https://retry.anthropic.test",
			APIKey:         "test-key-retry",
			APIFormat:      "anthropic",
			Models:         []string{model},
			DefaultTimeout: clientLimit,
			MaxConcurrent:  10,
		})
		if err != nil {
			t.Fatalf("anthropic.New: %v", err)
		}
		p.Through(stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
			if calls.Add(1) == 1 {
				return anthropicPipeResponse(r, 0, stallFrames, true)
			}
			return anthropicPipeResponse(r, 0, answerFrames(model, "retry after equal-limit silence"), false)
		}), admission.New("anthropic-retry", 10, time.Second))
		t.Cleanup(func() { _ = p.Close() })

		registry, err := providers.NewRegistry(cfg)
		if err != nil {
			t.Fatalf("providers.NewRegistry: %v", err)
		}
		t.Cleanup(func() { _ = registry.Close() })
		registry.RegisterProvider("anthropic-retry", p, []string{model})

		disableStreamingUsherForSynctest(t)

		tenantStore := tenant.NewStore()
		tenantStore.Set("org-retry", &tenant.OrgConfig{
			Routing: &tenant.RoutingConfig{
				Retry: &tenant.RetryConfig{
					Enabled:       true,
					MaxRetries:    1,
					InitialDelay:  retryDelay.String(),
					MaxDelay:      retryDelay.String(),
					Multiplier:    1,
					OnTimeout:     true,
					OnStatusCodes: []int{502, 503, 504},
				},
			},
		})
		keyStore := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
		k, rawKey := keyStore.Create("key-retry", "owner", nil, nil, map[string]string{"org_id": "org-retry"}, "off")
		k.KeyType = "internal"

		cbReg := routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)
		hm := routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), cbReg)
		h := NewHandlers(registry, pipeline.NewEngine(authplugin.New(keyStore, true)), 1<<20, limit, ceiling,
			nil, nil, nil, hm, map[string]time.Duration{model: limit}, nil, nil, nil,
			config.StreamingGuardrailConfig{}, testModelDBPtr(), tenantStore, nil, keyStore)

		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"think"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			req.Header.Set("Authorization", "Bearer "+rawKey)
			req.Header.Set(routing.HeaderBackoff, string(routing.BackoffConstant))
			req.Header.Set(routing.HeaderRetryDelayMs, "500")
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "retry after equal-limit silence") || !strings.Contains(w.Body.String(), "[DONE]") {
				t.Fatalf("status=%d elapsed=%v body=%s; want 200 with retry after equal-limit silence", w.Code, time.Since(began), w.Body.String())
			}
			if want := thinkStart + limit + retryDelay; time.Since(began) != want {
				t.Errorf("elapsed=%v, want %v", time.Since(began), want)
			}
			if calls.Load() != 2 {
				t.Errorf("calls=%d, want 2", calls.Load())
			}
		})
	})
}

func TestAnthropicThinkingEqualLimitsEdgeGuards(t *testing.T) {
	const (
		limit       = time.Minute
		clientLimit = 2 * time.Minute
		ceiling     = 5 * time.Minute
		thinkStart  = 10 * time.Second
	)
	stallFrames := []timedServerFrame{
		{0, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_stall\",\"model\":\"claude-sonnet-5-5\",\"usage\":{\"input_tokens\":5}}}\n\n"},
		{thinkStart, "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"thinking\",\"thinking\":\"\"}}\n\n"},
	}
	answerFrames := func(model, text string) []timedServerFrame {
		return []timedServerFrame{
			{0, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_ok\",\"model\":\"" + model + "\",\"usage\":{\"input_tokens\":5}}}\n\n"},
			{0, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"" + text + "\"}}\n\n"},
			{0, "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":3}}\n\n"},
			{0, "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"},
		}
	}

	t.Run("single-shot request without fallback failover or retry stays bounded at defaultTimeout", func(t *testing.T) {
		var calls atomic.Int32
		h := newSynctestAnthropicHandlers(t, clientLimit, limit, ceiling, nil,
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				calls.Add(1)
				return anthropicPipeResponse(r, 0, stallFrames, true)
			}))
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"think"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusGatewayTimeout {
				t.Fatalf("status=%d elapsed=%v body=%s; want 504", w.Code, time.Since(began), w.Body.String())
			}
			if want := thinkStart + limit; time.Since(began) != want {
				t.Errorf("elapsed=%v, want %v (must not widen single-shot to max_request_timeout)", time.Since(began), want)
			}
			if calls.Load() != 1 {
				t.Errorf("calls=%d, want 1", calls.Load())
			}
		})
	})

	t.Run("caller x-agentcc-timeout header strictly caps multi-attempt request", func(t *testing.T) {
		var primaryCalls, fallbackCalls atomic.Int32
		h := newSynctestAnthropicFallbackHandlers(t, clientLimit, clientLimit, limit, ceiling,
			map[string]time.Duration{"claude-sonnet-5-5": limit},
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				primaryCalls.Add(1)
				return anthropicPipeResponse(r, 0, stallFrames, true)
			}),
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				fallbackCalls.Add(1)
				return anthropicPipeResponse(r, 0, answerFrames("claude-haiku-5-5", "unexpected"), false)
			}),
		)
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"think"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			req.Header.Set("x-agentcc-timeout", "45s")
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusGatewayTimeout {
				t.Fatalf("status=%d elapsed=%v body=%s; want 504 at caller header", w.Code, time.Since(began), w.Body.String())
			}
			if want := 45 * time.Second; time.Since(began) != want {
				t.Errorf("elapsed=%v, want %v", time.Since(began), want)
			}
			if primaryCalls.Load() != 1 || fallbackCalls.Load() != 0 {
				t.Errorf("calls primary=%d fallback=%d, want 1 and 0", primaryCalls.Load(), fallbackCalls.Load())
			}
		})
	})

	t.Run("model_timeouts equal to max_request_timeout stays bounded at ceiling", func(t *testing.T) {
		var primaryCalls, fallbackCalls atomic.Int32
		h := newSynctestAnthropicFallbackHandlers(t, ceiling, ceiling, limit, ceiling,
			map[string]time.Duration{"claude-sonnet-5-5": ceiling},
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				primaryCalls.Add(1)
				return anthropicPipeResponse(r, 0, stallFrames, true)
			}),
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				fallbackCalls.Add(1)
				return anthropicPipeResponse(r, 0, answerFrames("claude-haiku-5-5", "unexpected"), false)
			}),
		)
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"think"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusGatewayTimeout {
				t.Fatalf("status=%d elapsed=%v body=%s; want 504 at ceiling", w.Code, time.Since(began), w.Body.String())
			}
			if time.Since(began) != ceiling {
				t.Errorf("elapsed=%v, want %v", time.Since(began), ceiling)
			}
			if primaryCalls.Load() != 1 || fallbackCalls.Load() != 0 {
				t.Errorf("calls primary=%d fallback=%d, want 1 and 0", primaryCalls.Load(), fallbackCalls.Load())
			}
		})
	})

	t.Run("provider failover without model_timeouts cuts silence at defaultTimeout and fails over", func(t *testing.T) {
		var p1Calls, p2Calls atomic.Int32
		h := newSynctestAnthropicMultiAttemptHandlers(t, clientLimit, limit, ceiling,
			nil, // no model_timeouts; defaultTimeout (1m) bounds attempt start/thinking-idle
			nil,
			[]struct {
				id string
				rt http.RoundTripper
			}{
				{
					id: "anthropic-1",
					rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
						p1Calls.Add(1)
						return anthropicPipeResponse(r, 0, stallFrames, true)
					}),
				},
				{
					id: "anthropic-2",
					rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
						p2Calls.Add(1)
						return anthropicPipeResponse(r, 0, answerFrames("claude-sonnet-5-5", "failover without model_timeouts"), false)
					}),
				},
			},
		)
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"think"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "failover without model_timeouts") || !strings.Contains(w.Body.String(), "[DONE]") {
				t.Fatalf("status=%d elapsed=%v body=%s; want 200 with failover without model_timeouts", w.Code, time.Since(began), w.Body.String())
			}
			if want := thinkStart + limit; time.Since(began) != want {
				t.Errorf("elapsed=%v, want %v", time.Since(began), want)
			}
			if p1Calls.Load() != 1 || p2Calls.Load() != 1 {
				t.Errorf("calls p1=%d p2=%d, want 1 and 1", p1Calls.Load(), p2Calls.Load())
			}
		})
	})

	t.Run("committed multi-attempt stream restores mid-stream silence bound to serving timeout", func(t *testing.T) {
		midStallFrames := []timedServerFrame{
			{0, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_mid\",\"model\":\"claude-sonnet-5-5\",\"usage\":{\"input_tokens\":5}}}\n\n"},
			{0, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"first chunk\"}}\n\n"},
		}
		h := newSynctestAnthropicMultiAttemptHandlers(t, clientLimit, limit, ceiling,
			nil,
			nil,
			[]struct {
				id string
				rt http.RoundTripper
			}{
				{
					id: "anthropic-1",
					rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
						return anthropicPipeResponse(r, 0, midStallFrames, true)
					}),
				},
				{
					id: "anthropic-2",
					rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
						return anthropicPipeResponse(r, 0, answerFrames("claude-sonnet-5-5", "unused"), false)
					}),
				},
			},
		)
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"messages":[{"role":"user","content":"hi"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.ChatCompletion(w, req)
			if !strings.Contains(w.Body.String(), "first chunk") || !strings.Contains(w.Body.String(), "timed out") {
				t.Fatalf("status=%d elapsed=%v body=%s; want first chunk followed by timeout", w.Code, time.Since(began), w.Body.String())
			}
			if time.Since(began) != limit {
				t.Errorf("elapsed=%v, want %v (restored defaultTimeout, not max_request_timeout or clientLimit)", time.Since(began), limit)
			}
		})
	})

	t.Run("AnthropicMessages routed stream equal-limits failover", func(t *testing.T) {
		var primaryCalls, fallbackCalls atomic.Int32
		h := newSynctestAnthropicFallbackHandlers(t, clientLimit, clientLimit, limit, ceiling,
			map[string]time.Duration{"claude-sonnet-5-5": limit},
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				primaryCalls.Add(1)
				return anthropicPipeResponse(r, 0, stallFrames, true)
			}),
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				fallbackCalls.Add(1)
				return anthropicPipeResponse(r, 0, answerFrames("claude-haiku-5-5", "messages fallback ok"), false)
			}),
		)
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","max_tokens":64,"stream":true,"messages":[{"role":"user","content":"think"}]}`
			req := httptest.NewRequest(http.MethodPost, "/v1/messages", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.AnthropicMessages(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "messages fallback ok") {
				t.Fatalf("status=%d elapsed=%v body=%s; want 200 with messages fallback ok", w.Code, time.Since(began), w.Body.String())
			}
			if want := thinkStart + limit; time.Since(began) != want {
				t.Errorf("elapsed=%v, want %v", time.Since(began), want)
			}
			if primaryCalls.Load() != 1 || fallbackCalls.Load() != 1 {
				t.Errorf("calls primary=%d fallback=%d, want 1 and 1", primaryCalls.Load(), fallbackCalls.Load())
			}
		})
	})

	t.Run("CreateResponse canonical stream equal-limits failover", func(t *testing.T) {
		var primaryCalls, fallbackCalls atomic.Int32
		h := newSynctestAnthropicFallbackHandlers(t, clientLimit, clientLimit, limit, ceiling,
			map[string]time.Duration{"claude-sonnet-5-5": limit},
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				primaryCalls.Add(1)
				return anthropicPipeResponse(r, 0, stallFrames, true)
			}),
			stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				fallbackCalls.Add(1)
				return anthropicPipeResponse(r, 0, answerFrames("claude-haiku-5-5", "responses fallback ok"), false)
			}),
		)
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			body := `{"model":"claude-sonnet-5-5","stream":true,"input":"think"}`
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(body)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.CreateResponse(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "responses fallback ok") {
				t.Fatalf("status=%d elapsed=%v body=%s; want 200 with responses fallback ok", w.Code, time.Since(began), w.Body.String())
			}
			if want := thinkStart + limit; time.Since(began) != want {
				t.Errorf("elapsed=%v, want %v", time.Since(began), want)
			}
			if primaryCalls.Load() != 1 || fallbackCalls.Load() != 1 {
				t.Errorf("calls primary=%d fallback=%d, want 1 and 1", primaryCalls.Load(), fallbackCalls.Load())
			}
		})
	})
}

func newSynctestNativeResponsesHandlers(
	t *testing.T,
	clientTimeout, defaultTimeout, maxTimeout time.Duration,
	modelTimeouts map[string]time.Duration,
	enableFailover bool,
	targetRTs []struct {
		id string
		rt http.RoundTripper
	},
) *Handlers {
	t.Helper()
	const model = "gpt-5.6"
	cfg := routingFixtureConfig()
	cfg.Server.DefaultRequestTimeout = defaultTimeout
	cfg.Server.MaxRequestTimeout = maxTimeout
	cfg.Routing.ModelTimeouts = modelTimeouts
	cfg.Routing.DefaultStrategy = "least-latency"
	targets := make([]config.RoutingTargetConfig, 0, len(targetRTs))
	for i, tr := range targetRTs {
		cfg.Providers[tr.id] = config.ProviderConfig{
			BaseURL:        "https://" + tr.id + ".openai.test",
			APIKey:         "test-key-" + tr.id,
			APIFormat:      "openai",
			Models:         []string{model},
			DefaultTimeout: clientTimeout,
			MaxConcurrent:  10,
		}
		targets = append(targets, config.RoutingTargetConfig{Provider: tr.id, Priority: i + 1})
	}
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{model: targets}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("providers.NewRegistry: %v", err)
	}
	t.Cleanup(func() { _ = registry.Close() })

	for _, tr := range targetRTs {
		p, ok := registry.GetProvider(tr.id)
		if !ok {
			t.Fatalf("provider %s not found in registry", tr.id)
		}
		op, ok := p.(*openai.Provider)
		if !ok {
			t.Fatalf("provider %s has type %T, want *openai.Provider", tr.id, p)
		}
		op.Through(tr.rt, admission.New(tr.id, 10, time.Second))
	}

	disableStreamingUsherForSynctest(t)

	cbReg := routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)
	hm := routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), cbReg)
	var fo *routing.Failover
	if enableFailover {
		fo = routing.NewFailover(config.FailoverConfig{
			Enabled:       true,
			MaxAttempts:   len(targetRTs),
			OnTimeout:     true,
			OnStatusCodes: []int{502, 503, 504},
		}, registry.Router(), nil, cbReg)
	}
	return NewHandlers(registry, pipeline.NewEngine(), 1<<20, defaultTimeout, maxTimeout,
		fo, nil, nil, hm, modelTimeouts, nil, nil, nil, config.StreamingGuardrailConfig{}, testModelDBPtr(), nil, nil, nil)
}

func nativeResponsesSSEResponse(req *http.Request, frames []timedServerFrame, holdOpen bool) (*http.Response, error) {
	return anthropicPipeResponse(req, 0, frames, holdOpen)
}

func TestNativeResponsesStreamFailover(t *testing.T) {
	const model = "gpt-5.6"
	okFrames := func(text string) []timedServerFrame {
		return []timedServerFrame{
			{0, "event: response.created\ndata: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_ok\",\"status\":\"in_progress\",\"model\":\"" + model + "\"}}\n\n"},
			{0, "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"" + text + "\"}\n\n"},
			{0, "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_ok\",\"status\":\"completed\",\"model\":\"" + model + "\",\"usage\":{\"input_tokens\":5,\"output_tokens\":3,\"total_tokens\":8}}}\n\n"},
		}
	}
	hangHeadersRT := func(counter *atomic.Int32) http.RoundTripper {
		return stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
			counter.Add(1)
			<-r.Context().Done()
			return nil, r.Context().Err()
		})
	}

	t.Run("multi-target failover when model_timeouts exceeds provider client timeout", func(t *testing.T) {
		const (
			clientLimit = time.Minute
			modelLimit  = 2 * time.Minute
			ceiling     = 5 * time.Minute
		)
		var p1Calls, p2Calls atomic.Int32
		h := newSynctestNativeResponsesHandlers(t, clientLimit, clientLimit, ceiling,
			map[string]time.Duration{model: modelLimit}, true,
			[]struct {
				id string
				rt http.RoundTripper
			}{
				{id: "openai-1", rt: hangHeadersRT(&p1Calls)},
				{id: "openai-2", rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					p2Calls.Add(1)
					return nativeResponsesSSEResponse(r, okFrames("native responses failover ok"), false)
				})},
			})
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-5.6","stream":true,"input":"hi"}`)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.CreateResponse(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "native responses failover ok") {
				t.Fatalf("status=%d elapsed=%v p1=%d p2=%d body=%s; want 200 from failover target 2",
					w.Code, time.Since(began), p1Calls.Load(), p2Calls.Load(), w.Body.String())
			}
			if took := time.Since(began); took != modelLimit {
				t.Errorf("elapsed=%v, want %v (attempt 1 times out at model_timeouts)", took, modelLimit)
			}
			if p1Calls.Load() != 1 || p2Calls.Load() != 1 {
				t.Errorf("calls p1=%d p2=%d, want 1 and 1", p1Calls.Load(), p2Calls.Load())
			}
		})
	})

	t.Run("multi-target failover when model_timeouts is shorter than provider client timeout", func(t *testing.T) {
		const (
			clientLimit = 2 * time.Minute
			modelLimit  = 30 * time.Second
			ceiling     = 5 * time.Minute
		)
		var p1Calls, p2Calls atomic.Int32
		h := newSynctestNativeResponsesHandlers(t, clientLimit, clientLimit, ceiling,
			map[string]time.Duration{model: modelLimit}, true,
			[]struct {
				id string
				rt http.RoundTripper
			}{
				{id: "openai-1", rt: hangHeadersRT(&p1Calls)},
				{id: "openai-2", rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					p2Calls.Add(1)
					return nativeResponsesSSEResponse(r, okFrames("short model timeout failover ok"), false)
				})},
			})
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-5.6","stream":true,"input":"hi"}`)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.CreateResponse(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "short model timeout failover ok") {
				t.Fatalf("status=%d elapsed=%v p1=%d p2=%d body=%s; want 200", w.Code, time.Since(began), p1Calls.Load(), p2Calls.Load(), w.Body.String())
			}
			if took := time.Since(began); took != modelLimit {
				t.Errorf("elapsed=%v, want %v (attempt 1 must not exceed shorter model_timeouts)", took, modelLimit)
			}
			if p1Calls.Load() != 1 || p2Calls.Load() != 1 {
				t.Errorf("calls p1=%d p2=%d, want 1 and 1", p1Calls.Load(), p2Calls.Load())
			}
		})
	})

	t.Run("multi-target failover without model_timeouts bounds at defaultTimeout", func(t *testing.T) {
		const (
			clientLimit  = 2 * time.Minute
			defaultLimit = time.Minute
			ceiling      = 5 * time.Minute
		)
		var p1Calls, p2Calls atomic.Int32
		h := newSynctestNativeResponsesHandlers(t, clientLimit, defaultLimit, ceiling,
			nil, true,
			[]struct {
				id string
				rt http.RoundTripper
			}{
				{id: "openai-1", rt: hangHeadersRT(&p1Calls)},
				{id: "openai-2", rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					p2Calls.Add(1)
					return nativeResponsesSSEResponse(r, okFrames("default timeout failover ok"), false)
				})},
			})
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-5.6","stream":true,"input":"hi"}`)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.CreateResponse(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "default timeout failover ok") {
				t.Fatalf("status=%d elapsed=%v body=%s; want 200", w.Code, time.Since(began), w.Body.String())
			}
			if took := time.Since(began); took != defaultLimit {
				t.Errorf("elapsed=%v, want %v", took, defaultLimit)
			}
			if p1Calls.Load() != 1 || p2Calls.Load() != 1 {
				t.Errorf("calls p1=%d p2=%d, want 1 and 1", p1Calls.Load(), p2Calls.Load())
			}
		})
	})

	t.Run("multi-target failover without model_timeouts preserves shorter provider client timeout", func(t *testing.T) {
		const (
			clientLimit  = time.Minute
			defaultLimit = 2 * time.Minute
			ceiling      = 5 * time.Minute
		)
		var p1Calls, p2Calls atomic.Int32
		h := newSynctestNativeResponsesHandlers(t, clientLimit, defaultLimit, ceiling,
			nil, true,
			[]struct {
				id string
				rt http.RoundTripper
			}{
				{id: "openai-1", rt: hangHeadersRT(&p1Calls)},
				{id: "openai-2", rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					p2Calls.Add(1)
					return nativeResponsesSSEResponse(r, okFrames("client timeout preserved ok"), false)
				})},
			})
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-5.6","stream":true,"input":"hi"}`)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.CreateResponse(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "client timeout preserved ok") {
				t.Fatalf("status=%d elapsed=%v body=%s; want 200", w.Code, time.Since(began), w.Body.String())
			}
			if took := time.Since(began); took != clientLimit {
				t.Errorf("elapsed=%v, want %v (shorter client.Timeout must stay intact without ExplicitTimeout)", took, clientLimit)
			}
			if p1Calls.Load() != 1 || p2Calls.Load() != 1 {
				t.Errorf("calls p1=%d p2=%d, want 1 and 1", p1Calls.Load(), p2Calls.Load())
			}
		})
	})

	t.Run("committed multi-target stream restores mid-stream silence timeout to serving timeout", func(t *testing.T) {
		const (
			clientLimit  = 2 * time.Minute
			defaultLimit = time.Minute
			ceiling      = 5 * time.Minute
		)
		midStall := []timedServerFrame{
			{0, "event: response.created\ndata: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_mid\",\"status\":\"in_progress\",\"model\":\"" + model + "\"}}\n\n"},
			{0, "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"first delta\"}\n\n"},
		}
		h := newSynctestNativeResponsesHandlers(t, clientLimit, defaultLimit, ceiling,
			nil, true,
			[]struct {
				id string
				rt http.RoundTripper
			}{
				{id: "openai-1", rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					return nativeResponsesSSEResponse(r, midStall, true)
				})},
				{id: "openai-2", rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					return nativeResponsesSSEResponse(r, okFrames("unused"), false)
				})},
			})
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-5.6","stream":true,"input":"hi"}`)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.CreateResponse(w, req)
			if !strings.Contains(w.Body.String(), "first delta") || !strings.Contains(w.Body.String(), "gateway_timeout") {
				t.Fatalf("status=%d elapsed=%v body=%s; want first delta followed by gateway_timeout", w.Code, time.Since(began), w.Body.String())
			}
			if took := time.Since(began); took != defaultLimit {
				t.Errorf("elapsed=%v, want %v (restored defaultTimeout, not max_request_timeout or clientLimit)", took, defaultLimit)
			}
		})
	})

	t.Run("single-shot native responses is not widened past model_timeouts", func(t *testing.T) {
		const (
			clientLimit = time.Minute
			modelLimit  = 2 * time.Minute
			ceiling     = 5 * time.Minute
		)
		var calls atomic.Int32
		h := newSynctestNativeResponsesHandlers(t, clientLimit, clientLimit, ceiling,
			map[string]time.Duration{model: modelLimit}, false,
			[]struct {
				id string
				rt http.RoundTripper
			}{
				{id: "openai-1", rt: hangHeadersRT(&calls)},
			})
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-5.6","stream":true,"input":"hi"}`)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.CreateResponse(w, req)
			if w.Code != http.StatusGatewayTimeout {
				t.Fatalf("status=%d elapsed=%v body=%s; want 504", w.Code, time.Since(began), w.Body.String())
			}
			if took := time.Since(began); took != modelLimit {
				t.Errorf("elapsed=%v, want %v (single-shot must not widen to max_request_timeout)", took, modelLimit)
			}
			if calls.Load() != 1 {
				t.Errorf("calls=%d, want 1", calls.Load())
			}
		})
	})

	t.Run("caller x-agentcc-timeout strictly caps multi-target native responses", func(t *testing.T) {
		const (
			clientLimit = time.Minute
			modelLimit  = 2 * time.Minute
			ceiling     = 5 * time.Minute
		)
		var p1Calls, p2Calls atomic.Int32
		h := newSynctestNativeResponsesHandlers(t, clientLimit, clientLimit, ceiling,
			map[string]time.Duration{model: modelLimit}, true,
			[]struct {
				id string
				rt http.RoundTripper
			}{
				{id: "openai-1", rt: hangHeadersRT(&p1Calls)},
				{id: "openai-2", rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					p2Calls.Add(1)
					return nativeResponsesSSEResponse(r, okFrames("unexpected"), false)
				})},
			})
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-5.6","stream":true,"input":"hi"}`)).WithContext(ctx)
			req.Header.Set("x-agentcc-timeout", "45s")
			w := httptest.NewRecorder()
			h.CreateResponse(w, req)
			if w.Code != http.StatusGatewayTimeout {
				t.Fatalf("status=%d elapsed=%v body=%s; want 504 at caller header", w.Code, time.Since(began), w.Body.String())
			}
			if want := 45 * time.Second; time.Since(began) != want {
				t.Errorf("elapsed=%v, want %v", time.Since(began), want)
			}
			if p1Calls.Load() != 1 || p2Calls.Load() != 0 {
				t.Errorf("calls p1=%d p2=%d, want 1 and 0", p1Calls.Load(), p2Calls.Load())
			}
		})
	})

	t.Run("committed native responses stream actively delivering events past servingTimeout completes within ceiling", func(t *testing.T) {
		const (
			clientLimit = time.Minute
			modelLimit  = 2 * time.Minute
			ceiling     = 5 * time.Minute
		)
		longFrames := []timedServerFrame{
			{0, "event: response.created\ndata: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_long\",\"status\":\"in_progress\",\"model\":\"" + model + "\"}}\n\n"},
			{50 * time.Second, "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"part1 \"}\n\n"},
			{50 * time.Second, "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"part2 \"}\n\n"},
			{50 * time.Second, "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"part3\"}\n\n"},
			{10 * time.Second, "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_long\",\"status\":\"completed\",\"model\":\"" + model + "\",\"usage\":{\"input_tokens\":5,\"output_tokens\":6,\"total_tokens\":11}}}\n\n"},
		}
		h := newSynctestNativeResponsesHandlers(t, clientLimit, clientLimit, ceiling,
			map[string]time.Duration{model: modelLimit}, true,
			[]struct {
				id string
				rt http.RoundTripper
			}{
				{id: "openai-1", rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					return nativeResponsesSSEResponse(r, longFrames, false)
				})},
				{id: "openai-2", rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					return nativeResponsesSSEResponse(r, okFrames("unused"), false)
				})},
			})
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-5.6","stream":true,"input":"long"}`)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.CreateResponse(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "part3") || !strings.Contains(w.Body.String(), "response.completed") {
				t.Fatalf("status=%d elapsed=%v body=%s; want 200 completed stream", w.Code, time.Since(began), w.Body.String())
			}
			if want := 160 * time.Second; time.Since(began) != want {
				t.Errorf("elapsed=%v, want %v", time.Since(began), want)
			}
		})
	})

	t.Run("PerAttemptTimeout triggers failover without truncating target 2 mid-stream idle limit", func(t *testing.T) {
		const (
			clientLimit       = time.Minute
			modelLimit        = 2 * time.Minute
			perAttemptTimeout = 40 * time.Second
			ceiling           = 5 * time.Minute
		)
		var p1Calls, p2Calls atomic.Int32
		slowGapFrames := []timedServerFrame{
			{0, "event: response.created\ndata: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_pa\",\"status\":\"in_progress\",\"model\":\"" + model + "\"}}\n\n"},
			{60 * time.Second, "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"survived past perAttempt\"}\n\n"},
			{0, "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_pa\",\"status\":\"completed\",\"model\":\"" + model + "\",\"usage\":{\"input_tokens\":5,\"output_tokens\":4,\"total_tokens\":9}}}\n\n"},
		}
		h := newSynctestNativeResponsesHandlers(t, clientLimit, clientLimit, ceiling,
			map[string]time.Duration{model: modelLimit}, false,
			[]struct {
				id string
				rt http.RoundTripper
			}{
				{id: "openai-1", rt: hangHeadersRT(&p1Calls)},
				{id: "openai-2", rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					p2Calls.Add(1)
					return nativeResponsesSSEResponse(r, slowGapFrames, false)
				})},
			})
		cbReg := routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)
		h.failover.Store(routing.NewFailover(config.FailoverConfig{
			Enabled:           true,
			MaxAttempts:       2,
			PerAttemptTimeout: perAttemptTimeout,
			OnTimeout:         true,
			OnStatusCodes:     []int{502, 503, 504},
		}, h.registry.Router(), nil, cbReg))
		synctest.Test(t, func(t *testing.T) {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-5.6","stream":true,"input":"hi"}`)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.CreateResponse(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "survived past perAttempt") {
				t.Fatalf("status=%d elapsed=%v p1=%d p2=%d body=%s; want 200", w.Code, time.Since(began), p1Calls.Load(), p2Calls.Load(), w.Body.String())
			}
			if want := perAttemptTimeout + 60*time.Second; time.Since(began) != want {
				t.Errorf("elapsed=%v, want %v", time.Since(began), want)
			}
			if p1Calls.Load() != 1 || p2Calls.Load() != 1 {
				t.Errorf("calls p1=%d p2=%d, want 1 and 1", p1Calls.Load(), p2Calls.Load())
			}
		})
	})

	t.Run("provider 429 at attempt deadline preserves 429 and fails over when on_timeout is false", func(t *testing.T) {
		const (
			clientLimit       = 2 * time.Minute
			defaultLimit      = time.Minute
			ceiling           = 5 * time.Minute
			perAttemptTimeout = time.Second
		)
		var p1Calls, p2Calls atomic.Int32
		h := newSynctestNativeResponsesHandlers(t, clientLimit, defaultLimit, ceiling,
			nil, true,
			[]struct {
				id string
				rt http.RoundTripper
			}{
				{id: "openai-1", rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					p1Calls.Add(1)
					return &http.Response{
						StatusCode: http.StatusTooManyRequests,
						Header:     http.Header{"Content-Type": []string{"application/json"}},
						Body: &delayOnCloseBody{
							Reader: strings.NewReader(`{"error":{"message":"primary rate limit","type":"rate_limit_error","code":"rate_limit_exceeded"}}`),
							delay:  2 * time.Second,
						},
					}, nil
				})},
				{id: "openai-2", rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					p2Calls.Add(1)
					return nativeResponsesSSEResponse(r, okFrames("native 429 backup ok"), false)
				})},
			})
		cbReg := routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)
		h.failover.Store(routing.NewFailover(config.FailoverConfig{
			Enabled:           true,
			MaxAttempts:       2,
			PerAttemptTimeout: perAttemptTimeout,
			OnStatusCodes:     []int{http.StatusTooManyRequests},
			OnTimeout:         false,
		}, h.registry.Router(), nil, cbReg))
		synctest.Test(t, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-5.6","stream":true,"input":"hi"}`)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.CreateResponse(w, req)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "native 429 backup ok") {
				t.Fatalf("status=%d p1=%d p2=%d body=%s; want 200 from failover target 2", w.Code, p1Calls.Load(), p2Calls.Load(), w.Body.String())
			}
			if p1Calls.Load() != 1 || p2Calls.Load() != 1 {
				t.Errorf("calls p1=%d p2=%d, want 1 and 1", p1Calls.Load(), p2Calls.Load())
			}
			if got := w.Header().Get("x-agentcc-provider"); got != "openai-2" {
				t.Errorf("x-agentcc-provider=%q, want openai-2", got)
			}
		})
	})

	t.Run("provider 429 at attempt deadline returns 429 rather than 504 when not failover-eligible", func(t *testing.T) {
		const (
			clientLimit       = 2 * time.Minute
			defaultLimit      = time.Minute
			ceiling           = 5 * time.Minute
			perAttemptTimeout = time.Second
		)
		var p1Calls, p2Calls atomic.Int32
		h := newSynctestNativeResponsesHandlers(t, clientLimit, defaultLimit, ceiling,
			nil, true,
			[]struct {
				id string
				rt http.RoundTripper
			}{
				{id: "openai-1", rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					p1Calls.Add(1)
					return &http.Response{
						StatusCode: http.StatusTooManyRequests,
						Header:     http.Header{"Content-Type": []string{"application/json"}},
						Body: &delayOnCloseBody{
							Reader: strings.NewReader(`{"error":{"message":"primary rate limit","type":"rate_limit_error","code":"rate_limit_exceeded"}}`),
							delay:  2 * time.Second,
						},
					}, nil
				})},
				{id: "openai-2", rt: stubRoundTripFunc(func(r *http.Request) (*http.Response, error) {
					p2Calls.Add(1)
					return nativeResponsesSSEResponse(r, okFrames("unused"), false)
				})},
			})
		cbReg := routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)
		h.failover.Store(routing.NewFailover(config.FailoverConfig{
			Enabled:           true,
			MaxAttempts:       2,
			PerAttemptTimeout: perAttemptTimeout,
			OnStatusCodes:     []int{http.StatusServiceUnavailable},
			OnTimeout:         false,
		}, h.registry.Router(), nil, cbReg))
		synctest.Test(t, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), ceiling)
			defer cancel()
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-5.6","stream":true,"input":"hi"}`)).WithContext(ctx)
			w := httptest.NewRecorder()
			h.CreateResponse(w, req)
			if w.Code != http.StatusTooManyRequests {
				t.Fatalf("status=%d p1=%d p2=%d body=%s; want 429 preserved", w.Code, p1Calls.Load(), p2Calls.Load(), w.Body.String())
			}
			if p1Calls.Load() != 1 || p2Calls.Load() != 0 {
				t.Errorf("calls p1=%d p2=%d, want 1 and 0", p1Calls.Load(), p2Calls.Load())
			}
		})
	})
}

type delayOnCloseBody struct {
	io.Reader
	delay time.Duration
}

func (b *delayOnCloseBody) Close() error {
	if b.delay > 0 {
		time.Sleep(b.delay)
	}
	return nil
}

func TestWrapAttemptTimeoutPreservesRealAPIErrors(t *testing.T) {
	parent := t.Context()
	attempt, cancel := context.WithTimeout(parent, 0)
	defer cancel()
	<-attempt.Done()

	provider429 := &models.APIError{
		Status:           http.StatusTooManyRequests,
		ProviderStatus:   http.StatusTooManyRequests,
		UpstreamStatus:   http.StatusTooManyRequests,
		Type:             models.ErrTypeRateLimit,
		Code:             "rate_limit_exceeded",
		Message:          "rate limited",
		ProviderRejected: true,
	}
	provider408 := &models.APIError{
		Status:           http.StatusRequestTimeout,
		ProviderStatus:   http.StatusRequestTimeout,
		UpstreamStatus:   http.StatusRequestTimeout,
		Type:             models.ErrTypeTimeout,
		Code:             "provider_408",
		Message:          "provider request timeout",
		ProviderRejected: true,
	}
	waited504 := models.ErrGatewayTimeout("upstream waited")
	waited504.WaitedForMemory = true
	skipErr := routing.SkipHop(nil, models.ReasonPolicy)
	customErr := errors.New("non-timeout transport refusal")

	preserved := []struct {
		name string
		err  error
	}{
		{"buffered 429", models.ErrTooManyRequests("primary rate limit")},
		{"provider 429", provider429},
		{"provider 400", models.ErrBadRequest("invalid_request", "bad input")},
		{"provider 503", models.ErrServiceUnavailable("overloaded")},
		{"provider-authored 408", provider408},
		{"already-classified 504 waited", waited504},
		{"skipped hop", skipErr},
		{"non-timeout custom error", customErr},
	}
	for _, tc := range preserved {
		t.Run("preserves_"+tc.name, func(t *testing.T) {
			got := wrapAttemptTimeout(parent, attempt, tc.err)
			if got != tc.err {
				t.Fatalf("wrapAttemptTimeout(%v) = %v, want original error %v", tc.err, got, tc.err)
			}
		})
	}

	converted := []struct {
		name        string
		err         error
		wantNotSent bool
	}{
		{"deadline exceeded", context.DeadlineExceeded, false},
		{"wrapped deadline exceeded", fmt.Errorf("stream start: %w", context.DeadlineExceeded), false},
		{"ended before send", models.ErrEndedBeforeSend(attempt), true},
		{"ended before call", models.ErrEndedBeforeCall(attempt), false},
	}
	for _, tc := range converted {
		t.Run("converts_"+tc.name, func(t *testing.T) {
			got := wrapAttemptTimeout(parent, attempt, tc.err)
			var apiErr *models.APIError
			if !errors.As(got, &apiErr) || apiErr.Status != http.StatusGatewayTimeout || models.NotSent(got) != tc.wantNotSent {
				t.Fatalf("wrapAttemptTimeout(%v) = %v (notSent=%t), want 504 gateway_timeout (notSent=%t)",
					tc.err, got, models.NotSent(got), tc.wantNotSent)
			}
		})
	}
}
