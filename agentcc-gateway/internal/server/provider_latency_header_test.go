package server

import (
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestSetAgentccHeadersEmitsProviderLatencyMs(t *testing.T) {
	h := &Handlers{}

	t.Run("emits integer milliseconds when provider timing is recorded", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.RequestID = "req-1"
		rc.Model = "gpt-4o"
		rc.Provider = "openai"
		rc.RecordTiming("provider", 47*time.Millisecond+800*time.Microsecond)

		w := httptest.NewRecorder()
		h.setAgentccHeaders(w, rc)

		if got := w.Header().Get("x-agentcc-provider-latency-ms"); got != "47" {
			t.Fatalf("x-agentcc-provider-latency-ms = %q, want %q", got, "47")
		}
		if got := w.Header().Get("x-agentcc-latency-ms"); got == "" {
			t.Fatalf("expected x-agentcc-latency-ms to be set")
		}
	})

	t.Run("emits zero when sub-millisecond provider timing is recorded", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.RequestID = "req-2"
		rc.Model = "gpt-4o"
		rc.Provider = "openai"
		rc.RecordTiming("provider", 250*time.Microsecond)

		w := httptest.NewRecorder()
		h.setAgentccHeaders(w, rc)

		if got := w.Header().Get("x-agentcc-provider-latency-ms"); got != "0" {
			t.Fatalf("x-agentcc-provider-latency-ms = %q, want %q", got, "0")
		}
	})

	t.Run("omits header when provider timing is absent", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.RequestID = "req-3"
		rc.Model = "gpt-4o"
		rc.Provider = "openai"
		rc.Flags.CacheHit = true

		w := httptest.NewRecorder()
		h.setAgentccHeaders(w, rc)

		if got := w.Header().Get("x-agentcc-provider-latency-ms"); got != "" {
			t.Fatalf("x-agentcc-provider-latency-ms = %q, want empty", got)
		}
	})

	t.Run("emits header on error responses when provider failed after timing", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.RequestID = "req-4"
		rc.Model = "gpt-4o"
		rc.Provider = "openai"
		rc.RecordTiming("provider", 123*time.Millisecond)

		w := httptest.NewRecorder()
		h.setAgentccErrorHeaders(w, rc)

		if got := w.Header().Get("x-agentcc-provider-latency-ms"); got != "123" {
			t.Fatalf("x-agentcc-provider-latency-ms = %q, want %q", got, "123")
		}
	})
}
