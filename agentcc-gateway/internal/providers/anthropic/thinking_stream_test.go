package anthropic

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

type timedSSEFrame struct {
	delay time.Duration
	raw   string
}

func newSynctestAnthropicProvider(t *testing.T, clientTimeout time.Duration, rt http.RoundTripper) *Provider {
	t.Helper()
	p, err := New("test-anthropic", config.ProviderConfig{
		BaseURL:        "https://api.anthropic.test",
		APIKey:         "test-key",
		DefaultTimeout: clientTimeout,
		MaxConcurrent:  10,
	})
	if err != nil {
		t.Fatalf("anthropic.New: %v", err)
	}
	p.Through(rt, admission.New("test-anthropic", 10, time.Second))
	t.Cleanup(func() { _ = p.Close() })
	return p
}

func ssePipeResponse(req *http.Request, headerDelay time.Duration, frames []timedSSEFrame, holdOpen bool) (*http.Response, error) {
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

func TestThinkingEventsExtendStreamLimitAndHandleSSEVariants(t *testing.T) {
	const limit = time.Minute
	req := &models.ChatCompletionRequest{
		Model:    "claude-opus-4-6",
		Stream:   true,
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"solve"`)}},
	}

	t.Run("thinking_delta and signature_delta without space after data colon", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			frames := []timedSSEFrame{
				{0, "data:{\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"model\":\"claude-opus-4-6\",\"usage\":{\"input_tokens\":5}}}\n\n"},
				{30 * time.Second, "data:{\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"thinking\",\"thinking\":\"\"}}\n\n"},
				{40 * time.Second, "data:{\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"step 1\"}}\n\n"},
				{40 * time.Second, "data:{\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"step 2\"}}\n\n"},
				{40 * time.Second, "data:{\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"signature_delta\",\"signature\":\"sig-abc\"}}\n\n"},
				{40 * time.Second, "data:{\"type\":\"content_block_stop\",\"index\":0}\n\n"},
				{10 * time.Second, "data:{\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"text_delta\",\"text\":\"final answer\"}}\n\n"},
				{0, "data:{\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":9}}\n\n"},
				{0, "data:{\"type\":\"message_stop\"}\n\n"},
			}
			p := newSynctestAnthropicProvider(t, 5*limit, roundTripFunc(func(r *http.Request) (*http.Response, error) {
				return ssePipeResponse(r, 0, frames, false)
			}))
			ctx, cancel := models.WithStreamLimit(context.Background(), limit)
			defer cancel()

			began := time.Now()
			chunks, errs := p.StreamChatCompletion(ctx, req)
			var text strings.Builder
			for ch := range chunks {
				for _, c := range ch.Choices {
					if c.Delta.Content != nil {
						text.WriteString(*c.Delta.Content)
					}
				}
			}
			for err := range errs {
				t.Fatalf("unexpected stream error after %v: %v", time.Since(began), err)
			}
			if _, waits := models.StreamStartDeadline(ctx); waits {
				t.Errorf("StreamStartDeadline still open after thinking events")
			}
			if got := text.String(); got != "final answer" {
				t.Errorf("text = %q, want %q", got, "final answer")
			}
			if took := time.Since(began); took < 3*limit {
				t.Errorf("elapsed = %v, want >= %v", took, 3*limit)
			}
		})
	})

	t.Run("event header without JSON type on thinking_delta and signature_delta", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			frames := []timedSSEFrame{
				{0, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_2\",\"model\":\"claude-opus-4-6\",\"usage\":{\"input_tokens\":5}}}\n\n"},
				{30 * time.Second, "event: content_block_delta\ndata: {\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"step 1\"}}\n\n"},
				{40 * time.Second, "event: content_block_delta\ndata: {\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"step 2\"}}\n\n"},
				{40 * time.Second, "event: content_block_delta\ndata: {\"index\":0,\"delta\":{\"type\":\"signature_delta\",\"signature\":\"sig-xyz\"}}\n\n"},
				{40 * time.Second, "event: content_block_delta\ndata: {\"index\":1,\"delta\":{\"type\":\"text_delta\",\"text\":\"done\"}}\n\n"},
				{0, "event: message_delta\ndata: {\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":4}}\n\n"},
				{0, "event: message_stop\ndata: {}\n\n"},
			}
			p := newSynctestAnthropicProvider(t, 5*limit, roundTripFunc(func(r *http.Request) (*http.Response, error) {
				return ssePipeResponse(r, 0, frames, false)
			}))
			ctx, cancel := models.WithStreamLimit(context.Background(), limit)
			defer cancel()

			began := time.Now()
			chunks, errs := p.StreamChatCompletion(ctx, req)
			var text strings.Builder
			for ch := range chunks {
				for _, c := range ch.Choices {
					if c.Delta.Content != nil {
						text.WriteString(*c.Delta.Content)
					}
				}
			}
			for err := range errs {
				t.Fatalf("unexpected stream error after %v: %v", time.Since(began), err)
			}
			if _, waits := models.StreamStartDeadline(ctx); waits {
				t.Errorf("StreamStartDeadline still open after thinking_delta/signature_delta")
			}
			if got := text.String(); got != "done" {
				t.Errorf("text = %q, want %q", got, "done")
			}
		})
	})

	t.Run("message_start plus ping only still times out at start deadline", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			p := newSynctestAnthropicProvider(t, 5*limit, roundTripFunc(func(r *http.Request) (*http.Response, error) {
				pr, pw := io.Pipe()
				go func() {
					defer pw.Close()
					_, _ = io.WriteString(pw, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_3\",\"model\":\"claude-opus-4-6\"}}\n\n")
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
			ctx, cancel := models.WithStreamLimit(context.Background(), limit)
			defer cancel()

			began := time.Now()
			chunks, errs := p.StreamChatCompletion(ctx, req)
			for range chunks {
			}
			var gotErr error
			for err := range errs {
				gotErr = err
			}
			if !errors.Is(ctx.Err(), context.DeadlineExceeded) {
				t.Fatalf("ctx.Err() = %v, want DeadlineExceeded (stream err=%v)", ctx.Err(), gotErr)
			}
			if _, waits := models.StreamStartDeadline(ctx); !waits {
				t.Errorf("StreamStartDeadline closed on ping-only stream")
			}
			if took := time.Since(began); took != limit {
				t.Errorf("elapsed = %v, want %v", took, limit)
			}
		})
	})

	t.Run("silence after thinking_delta still times out", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			frames := []timedSSEFrame{
				{0, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_4\",\"model\":\"claude-opus-4-6\"}}\n\n"},
				{10 * time.Second, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"hm\"}}\n\n"},
			}
			p := newSynctestAnthropicProvider(t, 5*limit, roundTripFunc(func(r *http.Request) (*http.Response, error) {
				return ssePipeResponse(r, 0, frames, true)
			}))
			ctx, cancel := models.WithStreamLimit(context.Background(), limit)
			defer cancel()

			began := time.Now()
			chunks, errs := p.StreamChatCompletion(ctx, req)
			for range chunks {
			}
			var gotErr error
			for err := range errs {
				gotErr = err
			}
			if !errors.Is(ctx.Err(), context.DeadlineExceeded) {
				t.Fatalf("ctx.Err() = %v, want DeadlineExceeded (stream err=%v)", ctx.Err(), gotErr)
			}
			if _, waits := models.StreamStartDeadline(ctx); waits {
				t.Errorf("StreamStartDeadline still open after thinking_delta")
			}
			if took := time.Since(began); took != limit+10*time.Second {
				t.Errorf("elapsed = %v, want %v", took, limit+10*time.Second)
			}
		})
	})
}

func TestAnthropicStreamExplicitTimeoutAboveClientDefault(t *testing.T) {
	const (
		clientLimit = time.Minute
		explicit    = 4 * time.Minute
		prefill     = 2 * time.Minute
	)
	req := &models.ChatCompletionRequest{
		Model:    "claude-opus-4-6",
		Stream:   true,
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"deep reasoning"`)}},
	}
	synctest.Test(t, func(t *testing.T) {
		frames := []timedSSEFrame{
			{0, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_r2a\",\"model\":\"claude-opus-4-6\",\"usage\":{\"input_tokens\":5}}}\n\n"},
			{20 * time.Second, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"working\"}}\n\n"},
			{90 * time.Second, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"signature_delta\",\"signature\":\"sig\"}}\n\n"},
			{10 * time.Second, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"text_delta\",\"text\":\"answer\"}}\n\n"},
			{0, "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":3}}\n\n"},
			{0, "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"},
		}
		p := newSynctestAnthropicProvider(t, clientLimit, roundTripFunc(func(r *http.Request) (*http.Response, error) {
			return ssePipeResponse(r, prefill, frames, false)
		}))
		ctx, cancel := models.WithStreamLimit(models.WithExplicitTimeout(context.Background(), explicit), explicit)
		defer cancel()

		began := time.Now()
		chunks, errs := p.StreamChatCompletion(ctx, req)
		var text strings.Builder
		for ch := range chunks {
			for _, c := range ch.Choices {
				if c.Delta.Content != nil {
					text.WriteString(*c.Delta.Content)
				}
			}
		}
		for err := range errs {
			t.Fatalf("unexpected error after %v: %v", time.Since(began), err)
		}
		if got := text.String(); got != "answer" {
			t.Errorf("text = %q, want %q", got, "answer")
		}
		if took := time.Since(began); took != prefill+120*time.Second {
			t.Errorf("elapsed = %v, want %v", took, prefill+120*time.Second)
		}
	})
}
