package routing

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// routingConfigKey has no common key format: only its registration as a
// configured credential marks it as one.
var routingConfigKey = "routing-config-credential-" + strings.Repeat("3", 16)

const routingShapedKey = "sk-ant-api03-" + "Pq8Pq8Pq8Pq8Pq8Pq8Pq8Pq8Pq8Pq8"

type routingLogBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *routingLogBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *routingLogBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// The last error a provider returned is served on the provider health
// endpoints; it keeps the diagnosis without a credential the upstream quoted.
func TestHealthMonitor_LastErrorOmitsProviderCredential(t *testing.T) {
	models.AddConfigSecrets(routingConfigKey)

	hm := NewHealthMonitor(nil, nil)
	hm.RecordError("openai", errors.New("invalid key "+routingConfigKey+" or "+routingShapedKey))

	got := hm.GetHealth("openai").LastError
	if strings.Contains(got, routingConfigKey) {
		t.Error("the configured credential reached last_error")
	}
	if strings.Contains(got, routingShapedKey) {
		t.Error("the key-shaped token reached last_error")
	}
	if !strings.Contains(got, "invalid key") {
		t.Errorf("last_error lost its diagnosis: %q", got)
	}
}

// A failed mirror request is logged and its error stored for the shadow
// results webhook; neither carries a credential the upstream quoted.
func TestMirror_FailureRecordsNoProviderCredential(t *testing.T) {
	models.AddConfigSecrets(routingConfigKey)

	logs := &routingLogBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(prev)

	target := &mockMirrorProvider{
		fn: func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
			return nil, &models.APIError{Status: 401, Code: "provider_authentication_error", Message: "invalid key " + routingConfigKey + " or " + routingShapedKey}
		},
	}
	m := NewMirror(config.MirrorConfig{
		Enabled: true,
		Rules:   []config.MirrorRule{{SourceModel: "gpt-4o", TargetProvider: "target", TargetModel: "target-model", SampleRate: 1.0}},
	}, func(id string) (MirrorProvider, bool) { return target, id == "target" })
	m.Store = NewShadowStore(10)

	m.ExecuteAsync(&models.ChatCompletionRequest{Model: "gpt-4o"}, "openai", "gpt-4o", &ProductionInfo{RequestID: "req-mirror"})

	deadline := time.Now().Add(5 * time.Second)
	for m.Store.Len() == 0 {
		if time.Now().After(deadline) {
			t.Fatal("the failed mirror result was never stored")
		}
		time.Sleep(10 * time.Millisecond)
	}
	results := m.Store.DrainAll()
	stored := results[0].ShadowError

	for sink, text := range map[string]string{"shadow_error": stored, "log": logs.String()} {
		if strings.Contains(text, routingConfigKey) {
			t.Errorf("the configured credential reached the %s", sink)
		}
		if strings.Contains(text, routingShapedKey) {
			t.Errorf("the key-shaped token reached the %s", sink)
		}
	}
	if !strings.Contains(stored, "invalid key") {
		t.Errorf("shadow_error lost its diagnosis: %q", stored)
	}
	if !strings.Contains(logs.String(), "mirror request failed") {
		t.Error("no mirror failure log line")
	}
}

func TestHealthMonitor_RecordErrorWithSecretsOmitsRequestOrgSecret(t *testing.T) {
	orgKey := "health-org-unshaped-secret-" + strings.Repeat("3", 16)
	hm := NewHealthMonitor(nil, nil)
	hm.RecordErrorWithSecrets("openai", errors.New("upstream rejected org key "+orgKey), orgKey)

	got := hm.GetHealth("openai").LastError
	if strings.Contains(got, orgKey) {
		t.Error("request org secret reached health monitor last_error")
	}
	if !strings.Contains(got, "upstream rejected org key") {
		t.Errorf("health monitor last_error lost diagnosis: %q", got)
	}
}

func TestMirror_ExecuteAsyncCheckedWithSecretsOmitsRequestOrgSecret(t *testing.T) {
	orgKey := "mirror-org-unshaped-secret-" + strings.Repeat("4", 16)

	logs := &routingLogBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(prev)

	target := &mockMirrorProvider{
		fn: func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
			return nil, errors.New("upstream rejected org key " + orgKey)
		},
	}
	m := NewMirror(config.MirrorConfig{
		Enabled: true,
		Rules:   []config.MirrorRule{{SourceModel: "gpt-4o", TargetProvider: "target", TargetModel: "target-model", SampleRate: 1.0}},
	}, func(id string) (MirrorProvider, bool) { return target, id == "target" })
	m.Store = NewShadowStore(10)

	m.ExecuteAsyncCheckedWithSecrets(
		&models.ChatCompletionRequest{Model: "gpt-4o"},
		"openai",
		"gpt-4o",
		&ProductionInfo{RequestID: "req-mirror-org-secret"},
		nil,
		orgKey,
	)

	deadline := time.Now().Add(5 * time.Second)
	for m.Store.Len() == 0 {
		if time.Now().After(deadline) {
			t.Fatal("failed mirror result was never stored")
		}
		time.Sleep(10 * time.Millisecond)
	}
	stored := m.Store.DrainAll()[0].ShadowError
	for sink, text := range map[string]string{"shadow_error": stored, "log": logs.String()} {
		if strings.Contains(text, orgKey) {
			t.Errorf("request org secret reached mirror %s", sink)
		}
	}
	if !strings.Contains(stored, "upstream rejected org key") {
		t.Errorf("mirror shadow_error lost diagnosis: %q", stored)
	}
}
