package bedrock

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

type timedBedrockFrame struct {
	delay time.Duration
	raw   []byte
}

func bedrockPipeTransport(t *testing.T, wantPathSubstr string, frames []timedBedrockFrame) http.RoundTripper {
	t.Helper()
	return roundTripFunc(func(r *http.Request) (*http.Response, error) {
		if wantPathSubstr != "" && !strings.Contains(r.URL.Path, wantPathSubstr) {
			t.Errorf("request path = %q, want substring %q", r.URL.Path, wantPathSubstr)
		}
		pr, pw := io.Pipe()
		go func() {
			defer pw.Close()
			for _, f := range frames {
				if f.delay > 0 {
					timer := time.NewTimer(f.delay)
					select {
					case <-r.Context().Done():
						timer.Stop()
						_ = pw.CloseWithError(r.Context().Err())
						return
					case <-timer.C:
					}
				}
				if _, err := pw.Write(f.raw); err != nil {
					return
				}
			}
		}()
		return &http.Response{
			StatusCode: http.StatusOK,
			Header:     http.Header{"Content-Type": []string{"application/vnd.amazon.eventstream"}},
			Body:       pr,
			Request:    r,
		}, nil
	})
}

func bedrockInvokeChunkFrame(t *testing.T, eventJSON string) []byte {
	t.Helper()
	payload, err := json.Marshal(map[string][]byte{"bytes": []byte(eventJSON)})
	if err != nil {
		t.Fatal(err)
	}
	return encodeEventStreamMessage(map[string]string{
		":message-type": "event",
		":event-type":   "chunk",
	}, payload)
}

func bedrockConverseEventFrame(eventType, eventJSON string) []byte {
	return encodeEventStreamMessage(map[string]string{
		":message-type": "event",
		":event-type":   eventType,
	}, []byte(eventJSON))
}

func bedrockExceptionFrame(eventType, payload string) []byte {
	return encodeEventStreamMessage(map[string]string{
		":message-type": "exception",
		":event-type":   eventType,
	}, []byte(payload))
}

// TestBedrockStreamActivityEvents verifies that both Bedrock Converse and
// Bedrock InvokeModel call models.StreamActivity on real thinking and content
// events while never recording activity on messageStart/message_start,
// ping/unknown events, or exception frames (both before and after thinking).
func TestBedrockStreamActivityEvents(t *testing.T) {
	const streamLimit = time.Minute

	type variant struct {
		name           string
		model          string
		pathSubstr     string
		msgStart       []byte
		unknownEvent   []byte
		thinkingStart  []byte
		thinkingDelta  []byte
		contentDelta   []byte
		exceptionEvent []byte
	}

	variants := []variant{
		{
			name:           "converse",
			model:          "us.anthropic.claude-3-5-sonnet-20241022-v2:0",
			pathSubstr:     "converse-stream",
			msgStart:       bedrockConverseEventFrame("messageStart", `{"role":"assistant"}`),
			unknownEvent:   bedrockConverseEventFrame("unknownEvent", `{"info":"ignore"}`),
			thinkingStart:  bedrockConverseEventFrame("contentBlockStart", `{"contentBlockIndex":0,"start":{}}`),
			thinkingDelta:  bedrockConverseEventFrame("contentBlockDelta", `{"contentBlockIndex":0,"delta":{"reasoningContent":{"text":"step 1"}}}`),
			contentDelta:   bedrockConverseEventFrame("contentBlockDelta", `{"contentBlockIndex":1,"delta":{"text":"answer"}}`),
			exceptionEvent: bedrockExceptionFrame("contentBlockDelta", `{"message":"throttled"}`),
		},
		{
			name:           "invoke_model",
			model:          "anthropic.claude-3-5-sonnet-20241022-v2:0",
			pathSubstr:     "invoke-with-response-stream",
			msgStart:       bedrockInvokeChunkFrame(t, `{"type":"message_start","message":{"id":"msg_1","model":"claude-3-5-sonnet"}}`),
			unknownEvent:   bedrockInvokeChunkFrame(t, `{"type":"ping"}`),
			thinkingStart:  bedrockInvokeChunkFrame(t, `{"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}`),
			thinkingDelta:  bedrockInvokeChunkFrame(t, `{"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"step 1"}}`),
			contentDelta:   bedrockInvokeChunkFrame(t, `{"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"answer"}}`),
			exceptionEvent: bedrockExceptionFrame("modelStreamErrorException", `{"message":"throttled"}`),
		},
	}

	for _, v := range variants {
		t.Run(v.name+"/non-activity events alone do not record StreamActivity", func(t *testing.T) {
			for _, tc := range []struct {
				name    string
				frames  []timedBedrockFrame
				wantErr bool
			}{
				{
					name: "messageStart and unknown event",
					frames: []timedBedrockFrame{
						{0, v.msgStart},
						{5 * time.Second, v.unknownEvent},
					},
				},
				{
					name: "exception event",
					frames: []timedBedrockFrame{
						{0, v.msgStart},
						{5 * time.Second, v.exceptionEvent},
					},
					wantErr: true,
				},
			} {
				t.Run(tc.name, func(t *testing.T) {
					synctest.Test(t, func(t *testing.T) {
						p := newConverseTestProvider(t, "https://bedrock-runtime.us-east-1.amazonaws.com", streamLimit,
							bedrockPipeTransport(t, v.pathSubstr, tc.frames))
						defer p.Close()

						ctx, cancel := models.WithStreamLimit(context.Background(), streamLimit)
						defer cancel()
						chunks, errs := p.StreamChatCompletion(ctx, &models.ChatCompletionRequest{
							Model:    v.model,
							Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
							Stream:   true,
						})
						for range chunks {
						}
						var gotErr error
						for err := range errs {
							gotErr = err
						}
						if tc.wantErr && gotErr == nil {
							t.Fatal("expected stream error on exception frame, got nil")
						}
						if models.StreamHasStarted(ctx) {
							t.Error("StreamHasStarted(ctx) = true, want false")
						}
						if ts, ok := models.StreamLastActivity(ctx); ok || !ts.IsZero() {
							t.Errorf("StreamLastActivity(ctx) = (%v, %v), want (zero, false)", ts, ok)
						}
					})
				})
			}
		})

		t.Run(v.name+"/thinking and content advance StreamActivity while start unknown and exception do not", func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				t0 := time.Now()
				// Gate each stage via explicit step channels so we observe exact
				// StreamLastActivity timestamps deterministically in synctest.
				type step struct {
					at  time.Duration
					raw []byte
				}
				steps := []step{
					{5 * time.Second, v.msgStart},
					{10 * time.Second, v.unknownEvent},
					{15 * time.Second, v.thinkingStart},
					{25 * time.Second, v.thinkingDelta},
					{35 * time.Second, v.unknownEvent},
					{40 * time.Second, v.msgStart},
					{45 * time.Second, v.contentDelta},
					{55 * time.Second, v.exceptionEvent},
				}

				pr, pw := io.Pipe()
				p := newConverseTestProvider(t, "https://bedrock-runtime.us-east-1.amazonaws.com", 5*time.Minute,
					roundTripFunc(func(r *http.Request) (*http.Response, error) {
						if !strings.Contains(r.URL.Path, v.pathSubstr) {
							t.Errorf("request path = %q, want substring %q", r.URL.Path, v.pathSubstr)
						}
						return &http.Response{
							StatusCode: http.StatusOK,
							Header:     http.Header{"Content-Type": []string{"application/vnd.amazon.eventstream"}},
							Body:       pr,
							Request:    r,
						}, nil
					}))
				defer p.Close()

				ctx, cancel := models.WithStreamLimit(context.Background(), 5*time.Minute)
				defer cancel()
				chunks, errs := p.StreamChatCompletion(ctx, &models.ChatCompletionRequest{
					Model:    v.model,
					Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
					Stream:   true,
				})
				go func() {
					for range chunks {
					}
				}()

				writeAt := func(s step) {
					if d := t0.Add(s.at).Sub(time.Now()); d > 0 {
						time.Sleep(d)
					}
					if _, err := pw.Write(s.raw); err != nil {
						t.Fatalf("pw.Write at %v: %v", s.at, err)
					}
					synctest.Wait()
				}

				// 1. messageStart + unknown event before thinking: no activity.
				writeAt(steps[0])
				if ts, ok := models.StreamLastActivity(ctx); ok || !ts.IsZero() {
					t.Fatalf("after messageStart: StreamLastActivity = (%v, %v), want (zero, false)", ts, ok)
				}
				writeAt(steps[1])
				if ts, ok := models.StreamLastActivity(ctx); ok || !ts.IsZero() {
					t.Fatalf("after unknown event: StreamLastActivity = (%v, %v), want (zero, false)", ts, ok)
				}

				// 2. contentBlockStart / content_block_start (thinking): starts & records t0+15s.
				writeAt(steps[2])
				if !models.StreamHasStarted(ctx) {
					t.Fatal("after thinking start: StreamHasStarted = false, want true")
				}
				if ts, ok := models.StreamLastActivity(ctx); !ok || !ts.Equal(t0.Add(15*time.Second)) {
					t.Fatalf("after thinking start: StreamLastActivity = (%v, %v), want (%v, true)", ts, ok, t0.Add(15*time.Second))
				}

				// 3. thinking delta advances activity to t0+25s.
				writeAt(steps[3])
				if ts, ok := models.StreamLastActivity(ctx); !ok || !ts.Equal(t0.Add(25*time.Second)) {
					t.Fatalf("after thinking delta: StreamLastActivity = (%v, %v), want (%v, true)", ts, ok, t0.Add(25*time.Second))
				}

				// 4. unknown/ping and messageStart after thinking must NOT advance lastActivity.
				writeAt(steps[4])
				if ts, ok := models.StreamLastActivity(ctx); !ok || !ts.Equal(t0.Add(25*time.Second)) {
					t.Fatalf("after post-thinking unknown event: StreamLastActivity = (%v, %v), want unchanged %v", ts, ok, t0.Add(25*time.Second))
				}
				writeAt(steps[5])
				if ts, ok := models.StreamLastActivity(ctx); !ok || !ts.Equal(t0.Add(25*time.Second)) {
					t.Fatalf("after post-thinking messageStart: StreamLastActivity = (%v, %v), want unchanged %v", ts, ok, t0.Add(25*time.Second))
				}

				// 5. real content delta advances activity to t0+45s.
				writeAt(steps[6])
				if ts, ok := models.StreamLastActivity(ctx); !ok || !ts.Equal(t0.Add(45*time.Second)) {
					t.Fatalf("after content delta: StreamLastActivity = (%v, %v), want (%v, true)", ts, ok, t0.Add(45*time.Second))
				}

				// 6. exception event must NOT advance lastActivity and must deliver an error.
				writeAt(steps[7])
				_ = pw.Close()
				var gotErr error
				for err := range errs {
					gotErr = err
				}
				if gotErr == nil {
					t.Fatal("expected error from exception frame, got nil")
				}
				if ts, ok := models.StreamLastActivity(ctx); !ok || !ts.Equal(t0.Add(45*time.Second)) {
					t.Fatalf("after exception: StreamLastActivity = (%v, %v), want unchanged %v", ts, ok, t0.Add(45*time.Second))
				}
			})
		})
	}
}
