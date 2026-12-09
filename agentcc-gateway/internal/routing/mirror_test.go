package routing

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

type failingMirrorProvider struct {
	err error
}

func (p *failingMirrorProvider) ChatCompletion(_ context.Context, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	return nil, p.err
}

type lockedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *lockedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *lockedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func TestMirrorRedactsProviderErrorsInLogsAndShadowStore(t *testing.T) {
	const (
		rawURLSecret   = "https://user:mirrorpass123@proxy.example.com/v1?api_key=sk-mirror-query-secret-9876543210"
		rawTokenURL    = "https://api.example.com/v1/chat?access_token=tok-mirror-bearer-secret-abcdef1234567890"
	)

	var logBuf lockedBuffer
	prevLogger := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logBuf, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(prevLogger)

	providerErr := errors.New("upstream dial failed: " + rawURLSecret + " fallback=" + rawTokenURL)
	m := NewMirror(config.MirrorConfig{
		Enabled: true,
		Rules: []config.MirrorRule{
			{
				SourceModel:    "gpt-4o",
				TargetProvider: "shadow-provider",
				TargetModel:    "gpt-4o-mini",
				SampleRate:     1.0,
				ExperimentID:   "exp-redact",
			},
		},
	}, func(providerID string) (MirrorProvider, bool) {
		if providerID == "shadow-provider" {
			return &failingMirrorProvider{err: providerErr}, true
		}
		return nil, false
	})
	if m == nil {
		t.Fatal("NewMirror returned nil")
	}
	m.Store = NewShadowStore(16)

	req := &models.ChatCompletionRequest{
		Model: "gpt-4o",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"hello"`)},
		},
	}
	m.ExecuteAsync(req, "openai", "gpt-4o", &ProductionInfo{
		RequestID:  "req-mirror-redact",
		Model:      "gpt-4o",
		Response:   "hi",
		LatencyMs:  42,
		Tokens:     10,
		StatusCode: 200,
	})

	deadline := time.Now().Add(2 * time.Second)
	var results []ShadowResult
	for time.Now().Before(deadline) {
		results = m.Store.DrainAll()
		if len(results) > 0 {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if len(results) != 1 {
		t.Fatalf("expected 1 shadow result, got %d", len(results))
	}

	shadowErr := results[0].ShadowError
	logged := logBuf.String()
	for _, secret := range []string{"mirrorpass123", "sk-mirror-query-secret-9876543210", "tok-mirror-bearer-secret-abcdef1234567890"} {
		if strings.Contains(shadowErr, secret) {
			t.Errorf("ShadowError leaked secret %q: %s", secret, shadowErr)
		}
		if strings.Contains(logged, secret) {
			t.Errorf("mirror slog output leaked secret %q: %s", secret, logged)
		}
	}
	if !strings.Contains(shadowErr, "REDACTED") {
		t.Errorf("expected redacted marker in ShadowError, got %q", shadowErr)
	}
}
