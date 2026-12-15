package accountpool

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestPoolPolicyFallbackToBYOKDefaultAndUpdate(t *testing.T) {
	mgr, err := NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	admin := Caller{WorkspaceID: "ws-policy", UserID: "u-admin", IsAdmin: true}

	def := mgr.GetPolicy("ws-policy")
	if !def.FallbackToBYOK {
		t.Fatalf("DefaultPoolPolicy().FallbackToBYOK = false, want true")
	}

	disabled := false
	updated, err := mgr.UpdatePolicy(admin, UpdatePolicyRequest{FallbackToBYOK: &disabled})
	if err != nil {
		t.Fatalf("UpdatePolicy: %v", err)
	}
	if updated.FallbackToBYOK {
		t.Fatalf("updated.FallbackToBYOK = true, want false")
	}
	if got := mgr.GetPolicy("ws-policy"); got.FallbackToBYOK {
		t.Fatalf("GetPolicy after update = true, want false")
	}

	enabled := true
	updated, err = mgr.UpdatePolicy(admin, UpdatePolicyRequest{FallbackToBYOK: &enabled})
	if err != nil {
		t.Fatalf("UpdatePolicy re-enable: %v", err)
	}
	if !updated.FallbackToBYOK {
		t.Fatalf("updated.FallbackToBYOK = false, want true")
	}
}

func TestBuiltinOAuthProvidersIncludesQwenOAuth(t *testing.T) {
	providers := BuiltinOAuthProviders()
	spec, ok := providers["qwen-oauth"]
	if !ok {
		t.Fatalf("expected qwen-oauth in BuiltinOAuthProviders()")
	}
	if spec.TargetProvider != "qwen" || spec.AuthURL == "" || spec.TokenURL == "" {
		t.Fatalf("unexpected qwen-oauth spec: %+v", spec)
	}
	for _, raw := range []string{"qwen", "qwen-oauth", "dashscope", "QWEN-OAUTH"} {
		if got := NormalizeOAuthProviderID(raw); got != "qwen-oauth" {
			t.Fatalf("NormalizeOAuthProviderID(%q) = %q, want qwen-oauth", raw, got)
		}
	}
}

type rewriteHostTransport struct {
	targetURL string
	base      http.RoundTripper
}

func (rt rewriteHostTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	cloned := req.Clone(req.Context())
	target, err := http.NewRequestWithContext(req.Context(), req.Method, rt.targetURL, req.Body)
	if err != nil {
		return nil, err
	}
	target.Header = cloned.Header
	return rt.base.RoundTrip(target)
}

func TestCodexStreamChatCompletionStopsOnCancelAndHandlesOutputItemDone(t *testing.T) {
	t.Run("stops cleanly when ctx cancelled and consumer stops reading", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			flusher, _ := w.(http.Flusher)
			// Emit > 100 chunks (well above buffer size 32) so unguarded sends would deadlock.
			for i := 0; i < 120; i++ {
				_, _ = fmt.Fprintf(w, "data: {\"type\":\"response.output_text.delta\",\"delta\":\"tok-%d \"}\n\n", i)
				if flusher != nil {
					flusher.Flush()
				}
			}
			_, _ = fmt.Fprint(w, "data: {\"type\":\"response.completed\"}\n\n")
		}))
		defer srv.Close()

		client := &http.Client{Transport: rewriteHostTransport{targetURL: srv.URL, base: srv.Client().Transport}}
		p := NewCodexUpstreamProvider("test-token", "acct-1", "", client)
		ctx, cancel := context.WithCancel(context.Background())
		chunks, errCh := p.StreamChatCompletion(ctx, &models.ChatCompletionRequest{
			Model:    "gpt-5.4",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		})

		// Read one chunk then cancel without draining the rest.
		select {
		case <-chunks:
		case <-time.After(3 * time.Second):
			t.Fatal("timed out waiting for first chunk")
		}
		cancel()

		// Both channels must close promptly (proving the producer goroutine exited without leaking).
		deadline := time.After(3 * time.Second)
		for {
			select {
			case _, ok := <-errCh:
				if !ok {
					return
				}
			case <-deadline:
				t.Fatal("StreamChatCompletion producer goroutine leaked after ctx cancel")
			}
		}
	})

	t.Run("emits function_call arguments from response.output_item.done when no delta sent", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = fmt.Fprint(w, "data: {\"type\":\"response.output_item.added\",\"item\":{\"id\":\"fc_1\",\"call_id\":\"call_1\",\"type\":\"function_call\",\"name\":\"get_weather\"}}\n\n")
			_, _ = fmt.Fprint(w, "data: {\"type\":\"response.output_item.done\",\"item\":{\"id\":\"fc_1\",\"call_id\":\"call_1\",\"type\":\"function_call\",\"name\":\"get_weather\",\"arguments\":\"{\\\"city\\\":\\\"SF\\\"}\"}}\n\n")
			_, _ = fmt.Fprint(w, "data: {\"type\":\"response.completed\"}\n\n")
		}))
		defer srv.Close()

		client := &http.Client{Transport: rewriteHostTransport{targetURL: srv.URL, base: srv.Client().Transport}}
		p := NewCodexUpstreamProvider("test-token", "acct-1", "", client)
		chunks, errCh := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
			Model:    "gpt-5.4",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"weather"`)}},
		})

		var gotArgs string
		for ch := range chunks {
			for _, c := range ch.Choices {
				for _, tc := range c.Delta.ToolCalls {
					if tc.Function != nil {
						gotArgs += tc.Function.Arguments
					}
				}
			}
		}
		if err := <-errCh; err != nil {
			t.Fatalf("unexpected stream error: %v", err)
		}
		if gotArgs != `{"city":"SF"}` {
			t.Fatalf("tool arguments = %q, want %q", gotArgs, `{"city":"SF"}`)
		}
	})
}
