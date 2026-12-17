package logging

import (
	"context"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	otelpkg "github.com/futureagi/agentcc-gateway/internal/otel"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	otelplugin "github.com/futureagi/agentcc-gateway/internal/plugins/otel"
)

// spanSink keeps the spans the otel plugin exports.
type spanSink struct {
	mu    sync.Mutex
	spans []*otelpkg.Span
}

func (s *spanSink) Export(spans []*otelpkg.Span) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.spans = append(s.spans, spans...)
	return nil
}

func (*spanSink) Shutdown() error { return nil }

// TH-15426: the request's SERVER span exports the status the request log
// records, from the one derivation (models.ResponseStatus), in the cases
// where the two used to disagree (a non-streamed client abort, a timeout
// before the provider call) and the ordinary ones.
func TestRequestLogStatusMatchesServerSpan(t *testing.T) {
	expired := func() (context.Context, context.CancelFunc) {
		return context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	}
	cases := []struct {
		name     string
		ctx      func() (context.Context, context.CancelFunc)
		answer   bool
		provider pipeline.ProviderFunc
		want     int
	}{
		{name: "answered", answer: true, want: 200},
		{
			name: "non-streamed client abort",
			provider: func(_ context.Context, rc *models.RequestContext) error {
				rc.SetMetadata("call_end", "client_cancelled")
				return context.Canceled
			},
			want: 499,
		},
		{name: "timeout before the provider call", ctx: expired, want: 408},
		{
			name: "provider failure",
			provider: func(context.Context, *models.RequestContext) error {
				return models.ErrUpstreamProvider(503, "provider unavailable")
			},
			want: 502,
		},
		{
			name:   "streamed answer the client closed",
			answer: true,
			provider: func(_ context.Context, rc *models.RequestContext) error {
				rc.SetMetadata("stream_outcome", "cancelled")
				return nil
			},
			want: 499,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			rc := errorSourceRequest(t, nil, nil)
			rc.EndpointType = "chat"
			if tc.answer {
				rc.Response = &models.ChatCompletionResponse{Model: rc.Model}
			}
			ctx, cancel := context.Background(), context.CancelFunc(func() {})
			if tc.ctx != nil {
				ctx, cancel = tc.ctx()
			}
			defer cancel()
			provider := tc.provider
			if provider == nil {
				provider = func(context.Context, *models.RequestContext) error { return nil }
			}
			sink := &spanSink{}
			e := pipeline.NewEngine(otelplugin.NewWithExporter(sink, 1.0, true))
			_ = e.Process(models.WithHTTPRoute(ctx, "POST", "/v1/chat/completions"), rc, provider)

			rec := buildRecord(rc, config.RequestLoggingConfig{Enabled: true})
			if len(sink.spans) == 0 {
				t.Fatal("no span exported")
			}
			spanStatus := sink.spans[0].Attributes["http.response.status_code"]
			if rec.StatusCode != tc.want || spanStatus != tc.want {
				t.Fatalf("request log status %d, span status %v, want both %d", rec.StatusCode, spanStatus, tc.want)
			}
		})
	}
}
