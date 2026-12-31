package server

import (
	"bytes"
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

type stubRoundTripFunc func(*http.Request) (*http.Response, error)

func (f stubRoundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

type timedServerFrame struct {
	delay time.Duration
	raw   string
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

	// Start the process-wide streaming usher outside any synctest bubble.
	warm := streaming.NewFlusher(httptest.NewRecorder(), streaming.Stream{})
	warm.Sent(1)
	warm.Sent(1)
	warm.Rest()
	warm.End()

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

	warm := streaming.NewFlusher(httptest.NewRecorder(), streaming.Stream{})
	warm.Sent(1)
	warm.Sent(1)
	warm.Rest()
	warm.End()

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
