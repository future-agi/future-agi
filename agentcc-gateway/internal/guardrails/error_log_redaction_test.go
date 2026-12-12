package guardrails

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
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

type guardrailLogBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *guardrailLogBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *guardrailLogBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// A guardrail backed by a remote service can fail with that service's error
// text, which can quote a credential back. The static and dynamic guardrail
// error log lines keep the diagnosis without it.
func TestGuardrailErrorLogOmitsCredential(t *testing.T) {
	configKey := "guardrail-config-credential-" + strings.Repeat("8", 16)
	shapedKey := "sk-proj-" + strings.Repeat("Ry4", 12)
	models.AddConfigSecrets(configKey)

	logs := &guardrailLogBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
	defer slog.SetDefault(prev)

	failing := &mockGuardrail{
		name:   "remote-check",
		stage:  StagePre,
		result: &CheckResult{Err: errors.New("invalid key " + configKey + " or " + shapedKey)},
	}
	input := &CheckInput{Request: &models.ChatCompletionRequest{Model: "gpt-4o"}, Metadata: map[string]string{}}

	engine := NewEngine(config.GuardrailsConfig{
		Enabled:        true,
		FailOpen:       true,
		DefaultTimeout: 5 * time.Second,
		Rules:          []config.GuardrailRuleConfig{{Name: "remote-check", Stage: "pre", Mode: "sync", Action: "block"}},
	}, map[string]Guardrail{"remote-check": failing})
	engine.RunPre(context.Background(), input, nil, policy.RequestPolicyNone)

	(&GuardrailPlugin{}).runGuardrailSafe(context.Background(), failing, input, 5*time.Second, true)

	out := logs.String()
	for _, line := range []string{`msg="guardrail error"`, `msg="dynamic guardrail error"`} {
		if !strings.Contains(out, line) {
			t.Errorf("no %q log line", line)
		}
	}
	if strings.Contains(out, configKey) {
		t.Error("the configured credential reached the log")
	}
	if strings.Contains(out, shapedKey) {
		t.Error("the key-shaped token reached the log")
	}
	if !strings.Contains(out, "invalid key") {
		t.Error("the log lost the error's diagnosis")
	}
}

func TestGuardrailErrorLogOmitsRequestOrgSecret(t *testing.T) {
	orgKey := "guardrail-org-unshaped-secret-" + strings.Repeat("9", 16)

	logs := &guardrailLogBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
	defer slog.SetDefault(prev)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.AddLogSecrets(orgKey)
	ctx := models.WithRequestContext(context.Background(), rc)

	failing := &mockGuardrail{
		name:   "remote-check",
		stage:  StagePre,
		result: &CheckResult{Err: errors.New("upstream rejected org key " + orgKey)},
	}
	input := &CheckInput{Request: &models.ChatCompletionRequest{Model: "gpt-4o"}, Metadata: map[string]string{}}

	engine := NewEngine(config.GuardrailsConfig{
		Enabled:        true,
		FailOpen:       true,
		DefaultTimeout: 5 * time.Second,
		Rules:          []config.GuardrailRuleConfig{{Name: "remote-check", Stage: "pre", Mode: "sync", Action: "block"}},
	}, map[string]Guardrail{"remote-check": failing})
	engine.RunPre(ctx, input, nil, policy.RequestPolicyNone)
	(&GuardrailPlugin{}).runGuardrailSafe(ctx, failing, input, 5*time.Second, true)

	out := logs.String()
	for _, line := range []string{`msg="guardrail error"`, `msg="dynamic guardrail error"`} {
		if !strings.Contains(out, line) {
			t.Errorf("no %q log line", line)
		}
	}
	if strings.Contains(out, orgKey) {
		t.Error("request org secret reached guardrail error log")
	}
	if !strings.Contains(out, "upstream rejected org key") {
		t.Error("guardrail error log lost diagnosis")
	}
}
