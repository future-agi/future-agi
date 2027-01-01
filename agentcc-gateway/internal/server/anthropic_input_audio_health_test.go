package server

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The Anthropic adapter refuses an input_audio part before it sends anything, so the
// refusal is the gateway's and no provider health sample. A 400 that the provider itself
// answers still is one.
func TestInputAudioRefusalIsNotAProviderHealthSample(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			var posts atomic.Int32
			var refuse atomic.Bool
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost {
					w.WriteHeader(http.StatusNotFound)
					return
				}
				posts.Add(1)
				w.Header().Set("Content-Type", "application/json")
				if refuse.Load() {
					w.WriteHeader(http.StatusBadRequest)
					_, _ = io.WriteString(w, `{"type":"error","error":{"type":"invalid_request_error","message":"synthetic refusal"}}`)
					return
				}
				_, _ = io.WriteString(w, `{"id":"msg_1","type":"message","role":"assistant","model":"primary-model","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":1}}`)
			}))
			t.Cleanup(upstream.Close)

			cfg := config.DefaultConfig()
			cfg.Providers = map[string]config.ProviderConfig{
				"primary": {BaseURL: upstream.URL, APIKey: "fake", APIFormat: "anthropic", Models: []string{"primary-model"}},
			}
			capture := &attemptsCapture{}
			srv, _ := adaptiveServer(t, cfg, capture)
			send := func(stream bool, content string) *httptest.ResponseRecorder {
				body := fmt.Sprintf(`{"model":"primary-model","stream":%t,"messages":[{"role":"user","content":%s}]}`, stream, content)
				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
				req.Header.Set("Content-Type", "application/json")
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)
				return w
			}
			checkOrigin := func(want models.ErrorOrigin) {
				t.Helper()
				attempts, _, _, _ := capture.last()
				if len(attempts) != 1 || attempts[0].Outcome != models.OutcomeError || attempts[0].ErrorOrigin != want {
					t.Errorf("attempts = %+v, want one error with the origin %q", attempts, want)
				}
			}

			// One good answer first: without a sample there is no success rate to lower.
			if w := send(false, `"hi"`); w.Code != http.StatusOK {
				t.Fatalf("a good call: status %d: %s", w.Code, w.Body)
			}
			before := srv.handlers.healthMonitor.GetHealth("primary")
			if posts.Load() != 1 || before.RequestCount != 1 || before.ErrorCount != 0 || before.RecentSuccessRate != 1 {
				t.Fatalf("after a good call: %d upstream calls, health %+v; want one success", posts.Load(), before)
			}

			w := send(stream, `[{"type":"text","text":"listen"},{"type":"input_audio","input_audio":{"data":"UklGRg==","format":"wav"}}]`)
			var refusal models.ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &refusal); err != nil {
				t.Fatalf("the refusal is not one JSON body: %v: %s", err, w.Body)
			}
			if w.Code != http.StatusBadRequest || refusal.Error.Type != models.ErrTypeInvalidRequest || refusal.Error.Code != "unsupported_content" {
				t.Errorf("refusal = %d %s, want 400 invalid_request_error unsupported_content", w.Code, w.Body)
			}
			if got := w.Header().Get("Content-Type"); got != "application/json" {
				t.Errorf("the refusal has the content type %q, want application/json and no stream", got)
			}
			if n := posts.Load(); n != 1 {
				t.Errorf("the refused request made %d upstream calls, want none", n-1)
			}
			checkOrigin(models.OriginGateway)
			after := srv.handlers.healthMonitor.GetHealth("primary")
			if after.RequestCount != before.RequestCount || after.ErrorCount != before.ErrorCount || after.LastError != before.LastError || after.RecentSuccessRate != before.RecentSuccessRate {
				t.Errorf("the refusal changed the provider's health from %+v to %+v", before, after)
			}

			// The control: the provider's own 400 counts.
			refuse.Store(true)
			if w := send(stream, `"hi"`); w.Code != http.StatusBadRequest {
				t.Errorf("an upstream 400: status %d: %s", w.Code, w.Body)
			}
			if n := posts.Load(); n != 2 {
				t.Errorf("%d upstream calls after an upstream 400, want 2", n)
			}
			checkOrigin(models.OriginUpstream)
			counted := srv.handlers.healthMonitor.GetHealth("primary")
			if counted.RequestCount != before.RequestCount+1 || counted.ErrorCount != before.ErrorCount+1 || counted.LastError == "" || counted.RecentSuccessRate >= before.RecentSuccessRate {
				t.Errorf("an upstream 400 changed the provider's health from %+v to %+v, want one more failure", before, counted)
			}
		})
	}
}
