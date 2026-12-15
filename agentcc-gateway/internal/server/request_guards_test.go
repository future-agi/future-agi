package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

func buildMetaMap(n int) map[string]string {
	m := make(map[string]string, n)
	for i := 0; i < n; i++ {
		m[fmt.Sprintf("k%03d", i)] = "val"
	}
	return m
}

func TestEnforceCallerMetadataLimits_Header(t *testing.T) {
	okNext := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	handler := enforceCallerMetadataLimits(1 << 20)(okNext)

	// 64 keys allowed.
	raw64, _ := json.Marshal(buildMetaMap(MaxCallerMetadataKeys))
	req64 := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader([]byte(`{"model":"gpt-4o"}`)))
	req64.Header.Set("Content-Type", "application/json")
	req64.Header.Set("x-agentcc-metadata", string(raw64))
	rec64 := httptest.NewRecorder()
	handler.ServeHTTP(rec64, req64)
	if rec64.Code != http.StatusOK {
		t.Fatalf("64 header keys: status = %d, want 200 (body=%s)", rec64.Code, rec64.Body.String())
	}

	// 65 keys rejected with 400 invalid_metadata.
	raw65, _ := json.Marshal(buildMetaMap(MaxCallerMetadataKeys + 1))
	req65 := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader([]byte(`{"model":"gpt-4o"}`)))
	req65.Header.Set("Content-Type", "application/json")
	req65.Header.Set("x-agentcc-metadata", string(raw65))
	rec65 := httptest.NewRecorder()
	handler.ServeHTTP(rec65, req65)
	if rec65.Code != http.StatusBadRequest {
		t.Fatalf("65 header keys: status = %d, want 400", rec65.Code)
	}
	var errResp models.ErrorResponse
	if err := json.Unmarshal(rec65.Body.Bytes(), &errResp); err != nil {
		t.Fatalf("unmarshal error: %v", err)
	}
	if errResp.Error.Code != "invalid_metadata" {
		t.Fatalf("error.code = %q, want invalid_metadata", errResp.Error.Code)
	}
}

func TestEnforceCallerMetadataLimits_Body(t *testing.T) {
	var downstreamBody []byte
	okNext := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var buf bytes.Buffer
		_, _ = buf.ReadFrom(r.Body)
		downstreamBody = buf.Bytes()
		w.WriteHeader(http.StatusOK)
	})
	handler := enforceCallerMetadataLimits(1 << 20)(okNext)

	// 64 body metadata keys allowed and body preserved verbatim.
	body64, _ := json.Marshal(map[string]any{
		"model":    "gpt-4o",
		"metadata": buildMetaMap(MaxCallerMetadataKeys),
	})
	req64 := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(body64))
	req64.Header.Set("Content-Type", "application/json")
	rec64 := httptest.NewRecorder()
	handler.ServeHTTP(rec64, req64)
	if rec64.Code != http.StatusOK {
		t.Fatalf("64 body keys: status = %d, want 200", rec64.Code)
	}
	if !bytes.Equal(downstreamBody, body64) {
		t.Fatal("downstream body was not preserved")
	}

	// 65 body metadata keys rejected with 400 invalid_metadata.
	body65, _ := json.Marshal(map[string]any{
		"model":    "gpt-4o",
		"metadata": buildMetaMap(MaxCallerMetadataKeys + 1),
	})
	req65 := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(body65))
	req65.Header.Set("Content-Type", "application/json")
	rec65 := httptest.NewRecorder()
	handler.ServeHTTP(rec65, req65)
	if rec65.Code != http.StatusBadRequest {
		t.Fatalf("65 body keys: status = %d, want 400", rec65.Code)
	}
	var errResp models.ErrorResponse
	if err := json.Unmarshal(rec65.Body.Bytes(), &errResp); err != nil {
		t.Fatalf("unmarshal error: %v", err)
	}
	if errResp.Error.Code != "invalid_metadata" {
		t.Fatalf("error.code = %q, want invalid_metadata", errResp.Error.Code)
	}
}

func TestRejectDisabledCORSPreflight(t *testing.T) {
	called := false
	next := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		called = true
		w.WriteHeader(http.StatusUnauthorized)
	})
	handler := rejectDisabledCORSPreflight(next)

	req := httptest.NewRequest(http.MethodOptions, "/v1/chat/completions", nil)
	req.Header.Set("Origin", "https://app.example.com")
	req.Header.Set("Access-Control-Request-Method", "POST")
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)

	if rec.Code != http.StatusForbidden {
		t.Fatalf("status = %d, want 403", rec.Code)
	}
	if called {
		t.Fatal("preflight should be answered before auth middleware")
	}
}

func TestWriteErrorSetsGuardrailTriggeredHeader(t *testing.T) {
	rec := httptest.NewRecorder()
	models.WriteError(rec, models.ErrGuardrailBlocked("pii_detected", "blocked"))
	if rec.Code != http.StatusForbidden {
		t.Fatalf("status = %d, want 403", rec.Code)
	}
	if got := rec.Header().Get("x-agentcc-guardrail-triggered"); got != "true" {
		t.Fatalf("x-agentcc-guardrail-triggered = %q, want true", got)
	}
}

func TestEnforceCallerMetadataLimits_CombinedHeaderAndBody(t *testing.T) {
	okNext := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	handler := enforceCallerMetadataLimits(1 << 20)(okNext)

	headerMap := make(map[string]string, 40)
	for i := 0; i < 40; i++ {
		headerMap[fmt.Sprintf("h%02d", i)] = "v"
	}
	rawHeader, _ := json.Marshal(headerMap)

	bodyMap := make(map[string]string, 25)
	for i := 0; i < 25; i++ {
		bodyMap[fmt.Sprintf("b%02d", i)] = "v"
	}
	bodyBytes, _ := json.Marshal(map[string]any{
		"model":    "gpt-4o",
		"metadata": bodyMap,
	})

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(bodyBytes))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("x-agentcc-metadata", string(rawHeader))
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("40 header + 25 body keys: status = %d, want 400", rec.Code)
	}
}

type midStreamCancelProvider struct {
	firstSent chan struct{}
}

func (p *midStreamCancelProvider) ID() string { return "midstream-cancel" }
func (p *midStreamCancelProvider) ChatCompletion(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	return nil, models.ErrInternal("unused")
}
func (p *midStreamCancelProvider) StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	// Unbuffered: the first send completes only once the gateway has read
	// the chunk and started the stream, so firstSent (and the test's cancel)
	// always comes mid-stream, never before the stream has started.
	chunks := make(chan models.StreamChunk)
	errs := make(chan error, 1)
	go func() {
		defer close(chunks)
		defer close(errs)
		piece := "hello "
		chunks <- models.StreamChunk{
			ID:      "chatcmpl-cancel",
			Object:  "chat.completion.chunk",
			Created: time.Now().Unix(),
			Model:   req.Model,
			Choices: []models.StreamChoice{{Index: 0, Delta: models.Delta{Content: &piece}}},
		}
		select {
		case p.firstSent <- struct{}{}:
		default:
		}
		<-ctx.Done()
	}()
	return chunks, errs
}
func (p *midStreamCancelProvider) CreateEmbedding(context.Context, *models.EmbeddingRequest) (*models.EmbeddingResponse, error) {
	return nil, models.ErrInternal("unused")
}
func (p *midStreamCancelProvider) ListModels(context.Context) ([]models.ModelObject, error) {
	return []models.ModelObject{{ID: "cancel-stream-model", Object: "model", OwnedBy: "midstream-cancel"}}, nil
}
func (p *midStreamCancelProvider) Close() error { return nil }

type outcomeSpyPlugin struct {
	outcomeCh chan string
}

func (p *outcomeSpyPlugin) Name() string  { return "outcome-spy" }
func (p *outcomeSpyPlugin) Priority() int { return 900 }
func (p *outcomeSpyPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *outcomeSpyPlugin) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.outcomeCh <- rc.Metadata["stream_outcome"]
	return pipeline.ResultContinue()
}

func TestHandleStreamMidStreamClientCancelMarksOutcome(t *testing.T) {
	prov := &midStreamCancelProvider{firstSent: make(chan struct{}, 1)}
	spy := &outcomeSpyPlugin{outcomeCh: make(chan string, 1)}

	reg, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	reg.RegisterProvider(prov.ID(), prov, nil)
	engine := pipeline.NewEngine(spy)
	h := NewHandlers(reg, engine, 1<<20, 30*time.Second, 60*time.Second, nil, nil, nil, nil, nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, nil, nil, nil)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.RequestID = "req-midstream-cancel"
	rc.Model = "cancel-stream-model"
	rc.Provider = prov.ID()
	rc.IsStream = true
	rc.Request = &models.ChatCompletionRequest{
		Model:  "cancel-stream-model",
		Stream: true,
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"hi"`)},
		},
	}

	done := make(chan struct{})
	go func() {
		defer close(done)
		rec := httptest.NewRecorder()
		h.handleStream(ctx, rec, rc, prov, nil)
	}()

	select {
	case <-prov.firstSent:
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for first stream chunk")
	}
	// Cancel client context after first chunk is streamed.
	cancel()

	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("handleStream did not return after client cancel")
	}

	select {
	case got := <-spy.outcomeCh:
		if got != "cancelled" {
			t.Fatalf("post-plugin outcome = %q, want cancelled", got)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("post-plugin did not run on mid-stream cancel")
	}
}

func TestCallerMetadataKeyLengthAndValueSizeCaps(t *testing.T) {
	handler := enforceCallerMetadataLimits(10 << 20)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))

	// 128-char key and 8192-byte value accepted.
	okKey := strings.Repeat("k", MaxCallerMetadataKeyLength)
	okVal := strings.Repeat("v", MaxCallerMetadataValueBytes)
	okBody, _ := json.Marshal(map[string]any{
		"model":    "gpt-4o-mini",
		"metadata": map[string]string{okKey: okVal},
	})
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(okBody))
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("exact max key/value bounds: status = %d, want 200 (body=%s)", rec.Code, rec.Body.String())
	}

	// 200-char body key rejected with 400 invalid_metadata.
	longKeyBody, _ := json.Marshal(map[string]any{
		"model":    "gpt-4o-mini",
		"metadata": map[string]string{strings.Repeat("k", 200): "ok"},
	})
	req = httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(longKeyBody))
	req.Header.Set("Content-Type", "application/json")
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("200-char body key: status = %d, want 400", rec.Code)
	}
	var errResp models.ErrorResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &errResp); err != nil || errResp.Error.Code != "invalid_metadata" {
		t.Fatalf("200-char body key: got %s, want invalid_metadata", rec.Body.String())
	}

	// 200 KB body value rejected with 400 invalid_metadata.
	bigValBody, _ := json.Marshal(map[string]any{
		"model":    "gpt-4o-mini",
		"metadata": map[string]string{"big": strings.Repeat("x", 200*1024)},
	})
	req = httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(bigValBody))
	req.Header.Set("Content-Type", "application/json")
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("200KB body value: status = %d, want 400", rec.Code)
	}
	errResp = models.ErrorResponse{}
	if err := json.Unmarshal(rec.Body.Bytes(), &errResp); err != nil || errResp.Error.Code != "invalid_metadata" {
		t.Fatalf("200KB body value: got %s, want invalid_metadata", rec.Body.String())
	}

	// 200-char header key rejected with 400 invalid_metadata.
	longHeaderMeta, _ := json.Marshal(map[string]string{strings.Repeat("h", 200): "ok"})
	req = httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader([]byte(`{"model":"gpt-4o-mini"}`)))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("x-agentcc-metadata", string(longHeaderMeta))
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("200-char header key: status = %d, want 400", rec.Code)
	}

	// 9000-byte header value rejected with 400 invalid_metadata.
	bigHeaderMeta, _ := json.Marshal(map[string]string{"big": strings.Repeat("y", 9000)})
	req = httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader([]byte(`{"model":"gpt-4o-mini"}`)))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("x-agentcc-metadata", string(bigHeaderMeta))
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("9000B header value: status = %d, want 400", rec.Code)
	}
}
