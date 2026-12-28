package server

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

type decodeTurnDelayProvider struct {
	id   string
	body string
}

func (p *decodeTurnDelayProvider) ID() string   { return p.id }
func (p *decodeTurnDelayProvider) Name() string { return p.id }
func (p *decodeTurnDelayProvider) Type() string { return "openai" }
func (p *decodeTurnDelayProvider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	time.Sleep(2 * time.Millisecond)
	if _, err := answer.Read(ctx, &http.Response{Body: io.NopCloser(strings.NewReader(p.body)), ContentLength: -1}, 1<<20); err != nil {
		return nil, err
	}
	return &models.ChatCompletionResponse{
		ID:      "resp-1",
		Model:   req.Model,
		Choices: []models.Choice{{Index: 0, Message: models.Message{Role: "assistant"}}},
	}, nil
}
func (p *decodeTurnDelayProvider) StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	return nil, nil
}
func (p *decodeTurnDelayProvider) ListModels(ctx context.Context) ([]models.ModelObject, error) {
	return nil, nil
}
func (p *decodeTurnDelayProvider) HealthCheck(ctx context.Context) error { return nil }
func (p *decodeTurnDelayProvider) SupportsCapability(string) bool        { return false }
func (p *decodeTurnDelayProvider) Close() error                          { return nil }

func TestCallChatExcludesDecodeTurnWaitFromProviderLatencyAndTimeout(t *testing.T) {
	reg, err := providers.NewRegistry(&config.Config{})
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	prov := &decodeTurnDelayProvider{
		id:   "prov-decode-turn",
		body: `{"text":"` + strings.Repeat("x", 80<<10) + `"}`,
	}
	reg.RegisterProvider(prov.ID(), prov, []string{"gpt-4o"})

	tracker := routing.NewLatencyTracker(1.0)
	hm := routing.NewHealthMonitor(tracker, nil)
	h := &Handlers{
		registry:      reg,
		healthMonitor: hm,
	}

	// Set a 40ms attempt deadline; provider finishes reading in ~2ms, then
	// decode-turn wait sleeps 70ms (past the deadline).
	baseCtx, cancel := context.WithTimeout(context.Background(), 40*time.Millisecond)
	defer cancel()
	ctx, _ := answer.NewProviderDoneClock(baseCtx)
	ctx = answer.WithTurns(ctx, func(size int) func() {
		time.Sleep(70 * time.Millisecond)
		return func() {}
	})

	rc := &models.RequestContext{
		RequestID: "req-decode-turn",
		Model:     "gpt-4o",
		Provider:  prov.ID(),
		Request:   &models.ChatCompletionRequest{Model: "gpt-4o"},
		Metadata:  map[string]string{},
	}

	resp, err := h.callChat(ctx, rc, prov, prov.ID(), models.AttemptPrimary, nil)
	if err != nil {
		t.Fatalf("callChat error: %v", err)
	}
	if resp == nil || resp.ID != "resp-1" {
		t.Fatalf("unexpected resp: %+v", resp)
	}
	if ctx.Err() != context.DeadlineExceeded {
		t.Fatalf("expected deadline to expire during decode turn wait, got %v", ctx.Err())
	}
	if rc.Flags.Timeout {
		t.Fatal("rc.Flags.Timeout = true, want false when provider finished before deadline")
	}
	avgLatencyMs := tracker.Get(prov.ID())
	if avgLatencyMs < 1 || avgLatencyMs >= 40 {
		t.Fatalf("recorded provider latency = %.2fms, want [1, 40)ms (excluding 70ms decode-turn wait)", avgLatencyMs)
	}
}
