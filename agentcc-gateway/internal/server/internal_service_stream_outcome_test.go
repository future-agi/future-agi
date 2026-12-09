package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
)

type identCancelStreamWriter struct {
	*httptest.ResponseRecorder
	cancel context.CancelFunc
}

func (w *identCancelStreamWriter) Write(data []byte) (int, error) {
	n, err := w.ResponseRecorder.Write(data)
	if bytes.Contains(data, []byte("data:")) {
		w.cancel()
	}
	return n, err
}

func TestInternalServiceRealStreamTerminalAudit(t *testing.T) {
	for _, outcome := range []string{"refused", "failed", "cancelled"} {
		t.Run(outcome, func(t *testing.T) {
			sum := sha256.Sum256([]byte(identTestBearer))
			t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256", hex.EncodeToString(sum[:]))
			t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256_NEXT", "")
			t.Setenv("AGENTCC_INTERNAL_SERVICE_ORG", "")
			authStage := &keyAuth{}
			g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{
				extraPlugins: []pipeline.Plugin{authStage},
				blockAnswers: outcome == "refused",
				configure:    func(cfg *config.Config) { cfg.Security.InternalListenAddr = "127.0.0.1:0" },
			})
			authStage.p = authplugin.New(g.srv.keyStore, g.srv.cfg.Auth.Enabled)
			g.ledger.SetMicros("org-m", 10_000_000)
			if outcome != "refused" {
				p := &preparedStream{script: func(model string) []models.StreamChunk {
					text := "unchanged stream output"
					return []models.StreamChunk{{Model: model, Choices: []models.StreamChoice{{Delta: models.Delta{Content: &text}}}}}
				}}
				if outcome == "failed" {
					p.err = models.ErrInternal("private upstream detail")
				}
				prepareManagedStream(t, g, p)
			}
			var logs bytes.Buffer
			old := slog.Default()
			slog.SetDefault(slog.New(slog.NewJSONHandler(&logs, nil)))
			t.Cleanup(func() { slog.SetDefault(old) })
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"openai/gpt-6-sol","stream":true,"messages":[{"role":"user","content":"hello"}]}`)).WithContext(ctx)
			r.Header.Set("Idempotency-Key", nextInternalServiceTestKey())
			r.Header.Set("Authorization", "Bearer "+identTestBearer)
			r.Header.Set("X-Org-Id", "org-m")
			r.Header.Set("x-agentcc-billing-mode", "managed")
			w := httptest.NewRecorder()
			var writer http.ResponseWriter = w
			if outcome == "cancelled" {
				writer = &identCancelStreamWriter{ResponseRecorder: w, cancel: cancel}
			}
			g.srv.internalServer.Handler.ServeHTTP(writer, r)
			if w.Code != http.StatusOK {
				t.Fatalf("stream did not start: %d %s", w.Code, w.Body.String())
			}
			if outcome != "cancelled" {
				if !strings.Contains(w.Body.String(), "Internal service request refused") || strings.Contains(w.Body.String(), "private upstream detail") {
					t.Fatal("terminal stream error did not use the fixed message")
				}
				for _, frame := range strings.Split(w.Body.String(), "\n\n") {
					var envelope struct {
						Error *struct {
							Message string `json:"message"`
						} `json:"error"`
					}
					_ = json.Unmarshal([]byte(strings.TrimPrefix(frame, "data: ")), &envelope)
					if envelope.Error != nil && envelope.Error.Message != "Internal service request refused" {
						t.Fatal("guardrail or upstream details escaped through SSE")
					}
				}
			}
			rows := 0
			for _, line := range strings.Split(strings.TrimSpace(logs.String()), "\n") {
				var row map[string]any
				if err := json.Unmarshal([]byte(line), &row); err != nil {
					t.Fatal(err)
				}
				if row["msg"] == "internal_service_request" {
					rows++
					if row["outcome"] != outcome {
						t.Fatalf("outcome=%v, want %s", row["outcome"], outcome)
					}
				}
			}
			if rows != 1 {
				t.Fatalf("got %d service audits", rows)
			}
		})
	}
}
