package server

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

func TestLogMCPConnectErrorOmitsClientSecrets(t *testing.T) {
	token := "mcp-connect-unshaped-token-" + strings.Repeat("d", 16)
	apiKey := "mcp-connect-unshaped-key-" + strings.Repeat("e", 16)

	var buf bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, nil)))
	defer slog.SetDefault(prev)

	client := mcp.NewClient(mcp.ClientConfig{
		ServerID: "upstream-mcp",
		URL:      "http://127.0.0.1:1/mcp",
		Auth: mcp.AuthConfig{
			Type:  "bearer",
			Token: token,
			Key:   apiKey,
		},
	})
	err := errors.New("connect failed with " + token + " and " + apiKey)
	logMCPConnectError("upstream-mcp", err, client.LogSecrets()...)

	out := buf.String()
	if !strings.Contains(out, "failed to connect to MCP server") {
		t.Fatal("expected MCP connect failure log line")
	}
	if strings.Contains(out, token) {
		t.Error("MCP client token reached connect error log")
	}
	if strings.Contains(out, apiKey) {
		t.Error("MCP client key reached connect error log")
	}
	if !strings.Contains(out, "connect failed with") {
		t.Errorf("MCP connect error log lost diagnosis: %q", out)
	}
}

type stubHealthProvider struct {
	id string
}

func (s *stubHealthProvider) ID() string { return s.id }
func (s *stubHealthProvider) ChatCompletion(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	return nil, nil
}
func (s *stubHealthProvider) StreamChatCompletion(context.Context, *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	return nil, nil
}
func (s *stubHealthProvider) ListModels(context.Context) ([]models.ModelObject, error) {
	return nil, nil
}
func (s *stubHealthProvider) Close() error { return nil }

func TestRecordProviderOutcomePassesContextSecretsToHealthMonitor(t *testing.T) {
	orgKey := "health-ctx-unshaped-secret-" + strings.Repeat("f", 16)

	reg, err := providers.NewRegistry(&config.Config{})
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	prov := &stubHealthProvider{id: "openai"}
	reg.RegisterProvider("openai", prov, []string{"gpt-4o"})

	hm := routing.NewHealthMonitor(nil, nil)
	h := &Handlers{
		registry:      reg,
		healthMonitor: hm,
	}

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.AddLogSecrets(orgKey)
	ctx := models.WithRequestContext(context.Background(), rc)

	h.recordProviderOutcome(ctx, prov, 10*time.Millisecond, errors.New("upstream rejected "+orgKey))

	got := hm.GetHealth("openai").LastError
	if strings.Contains(got, orgKey) {
		t.Error("request org secret reached health monitor via recordProviderOutcome")
	}
	if !strings.Contains(got, "upstream rejected") {
		t.Errorf("health monitor last_error lost diagnosis: %q", got)
	}
}
