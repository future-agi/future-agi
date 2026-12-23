package twelvelabs

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func newTestProvider(t *testing.T, serverURL string) *Provider {
	t.Helper()
	p, err := New("test-twelvelabs", config.ProviderConfig{
		BaseURL: serverURL,
		APIKey:  "test-key",
	})
	if err != nil {
		t.Fatalf("New() error: %v", err)
	}
	return p
}

func TestNew_DefaultBaseURL(t *testing.T) {
	p, err := New("tl", config.ProviderConfig{APIKey: "k"})
	if err != nil {
		t.Fatalf("New() error: %v", err)
	}
	if p.baseURL != defaultBaseURL {
		t.Errorf("baseURL = %q, want %q", p.baseURL, defaultBaseURL)
	}
}

// ---------------------------------------------------------------------------
// extractVideoAndPrompt
// ---------------------------------------------------------------------------

func userMessage(t *testing.T, content any) models.Message {
	t.Helper()
	raw, err := json.Marshal(content)
	if err != nil {
		t.Fatalf("marshal content: %v", err)
	}
	return models.Message{Role: "user", Content: raw}
}

func TestExtractVideoAndPrompt_MultimodalURL(t *testing.T) {
	msg := userMessage(t, []map[string]any{
		{"type": "text", "text": "What happens in this video?"},
		{"type": "video_url", "video_url": map[string]string{"url": "https://example.com/clip.mp4"}},
	})
	video, prompt, err := extractVideoAndPrompt([]models.Message{msg})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if video.Type != "url" || video.URL != "https://example.com/clip.mp4" {
		t.Errorf("video = %+v", video)
	}
	if prompt != "What happens in this video?" {
		t.Errorf("prompt = %q", prompt)
	}
}

func TestExtractVideoAndPrompt_ImageURLPart(t *testing.T) {
	// OpenAI clients often only know the image_url part; accept it for video too.
	msg := userMessage(t, []map[string]any{
		{"type": "text", "text": "Summarize."},
		{"type": "image_url", "image_url": map[string]string{"url": "https://example.com/v.mp4"}},
	})
	video, _, err := extractVideoAndPrompt([]models.Message{msg})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if video.URL != "https://example.com/v.mp4" {
		t.Errorf("video.URL = %q", video.URL)
	}
}

func TestExtractVideoAndPrompt_AssetID(t *testing.T) {
	msg := userMessage(t, []map[string]any{
		{"type": "text", "text": "Describe it."},
		{"type": "input_asset", "asset_id": "asset_123"},
	})
	video, _, err := extractVideoAndPrompt([]models.Message{msg})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if video.Type != "asset_id" || video.AssetID != "asset_123" {
		t.Errorf("video = %+v", video)
	}
}

func TestExtractVideoAndPrompt_BareURLInString(t *testing.T) {
	msg := models.Message{Role: "user", Content: json.RawMessage(
		`"Describe https://example.com/clip.mp4 please"`)}
	video, prompt, err := extractVideoAndPrompt([]models.Message{msg})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if video.URL != "https://example.com/clip.mp4" {
		t.Errorf("video.URL = %q", video.URL)
	}
	if !strings.Contains(prompt, "Describe") || strings.Contains(prompt, "http") {
		t.Errorf("prompt should keep text and drop URL, got %q", prompt)
	}
}

func TestExtractVideoAndPrompt_NoVideo(t *testing.T) {
	msg := userMessage(t, []map[string]any{{"type": "text", "text": "hello"}})
	_, _, err := extractVideoAndPrompt([]models.Message{msg})
	if err == nil {
		t.Fatal("expected error when no video present")
	}
	apiErr, ok := err.(*models.APIError)
	if !ok || apiErr.Status != http.StatusBadRequest {
		t.Errorf("expected 400 APIError, got %v", err)
	}
}

func TestTranslateAnalyzeRequest_ClampsMaxTokens(t *testing.T) {
	small := 10
	req := &models.ChatCompletionRequest{
		Model:     "pegasus1.5",
		MaxTokens: &small,
		Messages: []models.Message{userMessage(t, []map[string]any{
			{"type": "text", "text": "go"},
			{"type": "video_url", "video_url": map[string]string{"url": "https://e.com/v.mp4"}},
		})},
	}
	ar, err := translateAnalyzeRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if ar.MaxTokens != 512 {
		t.Errorf("max_tokens = %d, want clamped to 512", ar.MaxTokens)
	}
	if ar.ModelName != "pegasus1.5" {
		t.Errorf("model = %q", ar.ModelName)
	}
}

func TestParseEmbeddingInput(t *testing.T) {
	one, err := parseEmbeddingInput(json.RawMessage(`"hello"`))
	if err != nil || len(one) != 1 || one[0] != "hello" {
		t.Fatalf("single = %v, err = %v", one, err)
	}
	many, err := parseEmbeddingInput(json.RawMessage(`["a","b"]`))
	if err != nil || len(many) != 2 {
		t.Fatalf("many = %v, err = %v", many, err)
	}
}

func TestEmbedResponse_FirstFloatVector(t *testing.T) {
	body := `{"model_name":"marengo3.0","text_embedding":{"segments":[{"float":[0.1,0.2,0.3]}]}}`
	var er embedResponse
	if err := json.Unmarshal([]byte(body), &er); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	v := er.firstFloatVector()
	if len(v) != 3 || v[0] != 0.1 {
		t.Errorf("vector = %v", v)
	}
}

func TestParseError(t *testing.T) {
	cases := []struct {
		name       string
		status     int
		body       string
		wantCode   string
		wantMsgSub string
	}{
		{
			name:       "upstream 401 maps to upstream provider error",
			status:     http.StatusUnauthorized,
			body:       `{"code":"api_key_invalid","message":"bad key"}`,
			wantCode:   "provider_401",
			wantMsgSub: "twelvelabs: bad key",
		},
		{
			name:       "upstream 400 maps to upstream provider error",
			status:     http.StatusBadRequest,
			body:       `{"code":"parameter_invalid","message":"bad param"}`,
			wantCode:   "provider_400",
			wantMsgSub: "twelvelabs: bad param",
		},
		{
			name:       "upstream 403 maps to upstream provider error",
			status:     http.StatusForbidden,
			body:       `{"code":"forbidden","message":"access denied"}`,
			wantCode:   "provider_403",
			wantMsgSub: "twelvelabs: access denied",
		},
		{
			name:       "upstream 429 maps to upstream provider error",
			status:     http.StatusTooManyRequests,
			body:       `{"code":"rate_limit_exceeded","message":"slow down"}`,
			wantCode:   "provider_429",
			wantMsgSub: "twelvelabs: slow down",
		},
		{
			name:       "upstream 503 non-json maps to upstream provider error",
			status:     http.StatusServiceUnavailable,
			body:       "temporarily unavailable",
			wantCode:   "provider_503",
			wantMsgSub: "twelvelabs error (HTTP 503): temporarily unavailable",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			apiErr := parseError(tc.status, []byte(tc.body))
			if apiErr.Status != http.StatusBadGateway {
				t.Errorf("status = %d, want %d", apiErr.Status, http.StatusBadGateway)
			}
			if apiErr.Type != models.ErrTypeUpstream {
				t.Errorf("type = %q, want %q", apiErr.Type, models.ErrTypeUpstream)
			}
			if apiErr.Code != tc.wantCode {
				t.Errorf("code = %q, want %q", apiErr.Code, tc.wantCode)
			}
			if apiErr.UpstreamStatus != tc.status {
				t.Errorf("upstream status = %d, want %d", apiErr.UpstreamStatus, tc.status)
			}
			if apiErr.ProviderStatus != tc.status {
				t.Errorf("provider status = %d, want %d", apiErr.ProviderStatus, tc.status)
			}
			if apiErr.Message != tc.wantMsgSub {
				t.Errorf("message = %q, want %q", apiErr.Message, tc.wantMsgSub)
			}
		})
	}
}

func TestChatCompletion_Upstream4xxReturnsUpstreamProviderError(t *testing.T) {
	cases := []struct {
		name     string
		status   int
		body     string
		wantCode string
	}{
		{
			name:     "401 provider key rejected",
			status:   http.StatusUnauthorized,
			body:     `{"code":"api_key_invalid","message":"invalid api key"}`,
			wantCode: "provider_401",
		},
		{
			name:     "400 upstream bad request",
			status:   http.StatusBadRequest,
			body:     `{"code":"parameter_invalid","message":"unsupported video format"}`,
			wantCode: "provider_400",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(tc.status)
				_, _ = w.Write([]byte(tc.body))
			}))
			defer srv.Close()

			p := newTestProvider(t, srv.URL)
			_, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model: "pegasus1.5",
				Messages: []models.Message{userMessage(t, []map[string]any{
					{"type": "text", "text": "Describe."},
					{"type": "video_url", "video_url": map[string]string{"url": "https://e.com/v.mp4"}},
				})},
			})
			if err == nil {
				t.Fatal("expected error, got nil")
			}
			apiErr, ok := err.(*models.APIError)
			if !ok {
				t.Fatalf("error type = %T, want *models.APIError", err)
			}
			if apiErr.Status != http.StatusBadGateway || apiErr.Type != models.ErrTypeUpstream || apiErr.Code != tc.wantCode {
				t.Errorf("got status=%d type=%q code=%q, want 502 %q %q", apiErr.Status, apiErr.Type, apiErr.Code, models.ErrTypeUpstream, tc.wantCode)
			}
			if apiErr.UpstreamStatus != tc.status || apiErr.ProviderStatus != tc.status {
				t.Errorf("got upstream=%d provider=%d, want %d", apiErr.UpstreamStatus, apiErr.ProviderStatus, tc.status)
			}
		})
	}
}

// ---------------------------------------------------------------------------
// httptest round-trips (no network)
// ---------------------------------------------------------------------------

func TestChatCompletion_RoundTrip(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/analyze" {
			t.Errorf("path = %q", r.URL.Path)
		}
		if r.Header.Get("x-api-key") != "test-key" {
			t.Errorf("missing x-api-key header")
		}
		var raw map[string]json.RawMessage
		if err := json.NewDecoder(r.Body).Decode(&raw); err != nil {
			t.Errorf("decode analyze body: %v", err)
			http.Error(w, "bad body", http.StatusBadRequest)
			return
		}
		var video videoContext
		_ = json.Unmarshal(raw["video"], &video)
		if video.URL != "https://e.com/v.mp4" {
			t.Errorf("video.url = %q", video.URL)
		}
		// Like the real /analyze endpoint, stream unless the body explicitly
		// says "stream": false (the vendor default is true).
		if string(raw["stream"]) != "false" {
			t.Errorf(`analyze body stream = %q, want explicit false`, string(raw["stream"]))
			w.Header().Set("Content-Type", "application/x-ndjson")
			_, _ = w.Write([]byte("{\"event_type\":\"stream_start\"}\n{\"event_type\":\"text_generation\",\"text\":\"A cat plays.\"}\n{\"event_type\":\"stream_end\"}\n"))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"event_type":"stream_start","id":"abc","data":"A cat plays.","finish_reason":"stop","usage":{"output_tokens":4,"input_tokens":1850}}`))
	}))
	defer srv.Close()

	p := newTestProvider(t, srv.URL)
	resp, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model: "pegasus1.5",
		Messages: []models.Message{userMessage(t, []map[string]any{
			{"type": "text", "text": "Describe."},
			{"type": "video_url", "video_url": map[string]string{"url": "https://e.com/v.mp4"}},
		})},
	})
	if err != nil {
		t.Fatalf("ChatCompletion error: %v", err)
	}
	var content string
	_ = json.Unmarshal(resp.Choices[0].Message.Content, &content)
	if content != "A cat plays." {
		t.Errorf("content = %q", content)
	}
	if resp.Usage == nil || resp.Usage.CompletionTokens != 4 || resp.Usage.PromptTokens != 1850 || resp.Usage.TotalTokens != 1854 {
		t.Errorf("usage = %+v, want prompt 1850, completion 4, total 1854", resp.Usage)
	}
	if !resp.Usage.HasPromptTokens() || !resp.Usage.HasCompletionTokens() {
		t.Errorf("usage counters not marked as reported: %+v", resp.Usage)
	}
	if resp.Choices[0].FinishReason != "stop" {
		t.Errorf("finish_reason = %q, want stop", resp.Choices[0].FinishReason)
	}
}

// The API's VideoContext takes "url", "asset_id" or "base64_string" as its
// type; an asset id sent under any other type is refused upstream.
func TestChatCompletion_AssetIDUsesTheAPIVideoType(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Video map[string]string `json:"video"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			http.Error(w, "bad body", http.StatusBadRequest)
			return
		}
		if body.Video["type"] != "asset_id" || body.Video["asset_id"] != "asset_123" {
			t.Errorf("video = %v, want type asset_id with asset_id asset_123", body.Video)
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"code":"parameter_invalid","message":"video.type is invalid"}`))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"abc","data":"An asset.","finish_reason":"stop","usage":{"output_tokens":2,"input_tokens":10}}`))
	}))
	defer srv.Close()

	p := newTestProvider(t, srv.URL)
	resp, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model: "pegasus1.5",
		Messages: []models.Message{userMessage(t, []map[string]any{
			{"type": "text", "text": "Describe it."},
			{"type": "input_asset", "asset_id": "asset_123"},
		})},
	})
	if err != nil {
		t.Fatalf("ChatCompletion error: %v", err)
	}
	var content string
	_ = json.Unmarshal(resp.Choices[0].Message.Content, &content)
	if content != "An asset." {
		t.Errorf("content = %q", content)
	}
}

// A reply cut at max_tokens or the context limit is reported as "length",
// and a reply that omits a counter leaves that counter unreported.
func TestTranslateAnalyzeResponse_LengthAndPartialUsage(t *testing.T) {
	var ar analyzeResponse
	if err := json.Unmarshal([]byte(`{"id":"x","data":"cut","finish_reason":"length","usage":{"output_tokens":2048}}`), &ar); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	resp := translateAnalyzeResponse(&ar, "pegasus1.5")
	if resp.Choices[0].FinishReason != "length" {
		t.Errorf("finish_reason = %q, want length", resp.Choices[0].FinishReason)
	}
	if resp.Usage == nil || resp.Usage.CompletionTokens != 2048 || !resp.Usage.HasCompletionTokens() {
		t.Errorf("usage = %+v, want 2048 reported completion tokens", resp.Usage)
	}
	if resp.Usage.HasPromptTokens() {
		t.Errorf("absent input_tokens read as a measured prompt count: %+v", resp.Usage)
	}
}

// The /analyze endpoint streams NDJSON by default, so the outbound body must
// carry an explicit "stream": false for the single-object parse to work.
func TestTranslateAnalyzeRequest_SendsStreamFalse(t *testing.T) {
	areq, err := translateAnalyzeRequest(&models.ChatCompletionRequest{
		Model: "pegasus1.5",
		Messages: []models.Message{userMessage(t, []map[string]any{
			{"type": "text", "text": "Describe."},
			{"type": "video_url", "video_url": map[string]string{"url": "https://e.com/v.mp4"}},
		})},
	})
	if err != nil {
		t.Fatalf("translateAnalyzeRequest error: %v", err)
	}
	body, err := json.Marshal(areq)
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(body, &raw); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	if got, ok := raw["stream"]; !ok || string(got) != "false" {
		t.Errorf("analyze body stream = %q (present=%v), want false; body=%s", string(got), ok, body)
	}
}

func TestCreateEmbedding_RoundTrip(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/embed" {
			t.Errorf("path = %q", r.URL.Path)
		}
		if ct := r.Header.Get("Content-Type"); !strings.HasPrefix(ct, "multipart/form-data") {
			t.Errorf("Content-Type = %q, want multipart/form-data", ct)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"model_name":"marengo3.0","text_embedding":{"segments":[{"float":[0.5,0.6]}]}}`))
	}))
	defer srv.Close()

	p := newTestProvider(t, srv.URL)
	resp, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{
		Model: "marengo3.0",
		Input: json.RawMessage(`"a person riding a bicycle"`),
	})
	if err != nil {
		t.Fatalf("CreateEmbedding error: %v", err)
	}
	if len(resp.Data) != 1 {
		t.Fatalf("data len = %d", len(resp.Data))
	}
	var vec []float64
	_ = json.Unmarshal(resp.Data[0].Embedding, &vec)
	if len(vec) != 2 || vec[0] != 0.5 {
		t.Errorf("vector = %v", vec)
	}
}

func TestTranslateAnalyzeRequest_RejectsUnrecognizedModel(t *testing.T) {
	msg := userMessage(t, []map[string]any{
		{"type": "text", "text": "Describe."},
		{"type": "video_url", "video_url": map[string]string{"url": "https://e.com/v.mp4"}},
	})

	for _, bad := range []string{"gpt-4o", "marengo3.0", "twelvelabs/unknown-model"} {
		_, err := translateAnalyzeRequest(&models.ChatCompletionRequest{
			Model:    bad,
			Messages: []models.Message{msg},
		})
		if err == nil {
			t.Fatalf("model %q: expected 400 error, got nil", bad)
		}
		apiErr, ok := err.(*models.APIError)
		if !ok {
			t.Fatalf("model %q: expected *models.APIError, got %T (%v)", bad, err, err)
		}
		if apiErr.Status != http.StatusBadRequest {
			t.Errorf("model %q: status = %d, want %d", bad, apiErr.Status, http.StatusBadRequest)
		}
	}

	// Empty model still falls back to defaultPegasusModel.
	areq, err := translateAnalyzeRequest(&models.ChatCompletionRequest{
		Model:    "",
		Messages: []models.Message{msg},
	})
	if err != nil {
		t.Fatalf("empty model: unexpected error: %v", err)
	}
	if areq.ModelName != defaultPegasusModel {
		t.Errorf("empty model: ModelName = %q, want %q", areq.ModelName, defaultPegasusModel)
	}
}

func TestCreateEmbedding_RejectsUnrecognizedModel(t *testing.T) {
	upstreamCalled := false
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		upstreamCalled = true
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	p := newTestProvider(t, srv.URL)
	for _, bad := range []string{"text-embedding-3-small", "pegasus1.5", "twelvelabs/unknown-embed"} {
		_, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{
			Model: bad,
			Input: json.RawMessage(`"hello"`),
		})
		if err == nil {
			t.Fatalf("model %q: expected 400 error, got nil", bad)
		}
		apiErr, ok := err.(*models.APIError)
		if !ok {
			t.Fatalf("model %q: expected *models.APIError, got %T (%v)", bad, err, err)
		}
		if apiErr.Status != http.StatusBadRequest {
			t.Errorf("model %q: status = %d, want %d", bad, apiErr.Status, http.StatusBadRequest)
		}
	}
	if upstreamCalled {
		t.Error("expected unrecognized embedding model to be rejected before any upstream call")
	}
}

// ---------------------------------------------------------------------------
// Live test (opt-in via TWELVELABS_API_KEY). Skipped in CI without a key.
// ---------------------------------------------------------------------------

func TestLive_MarengoEmbedding(t *testing.T) {
	key := os.Getenv("TWELVELABS_API_KEY")
	if key == "" {
		t.Skip("TWELVELABS_API_KEY not set; skipping live test")
	}
	p, err := New("tl-live", config.ProviderConfig{APIKey: key})
	if err != nil {
		t.Fatalf("New() error: %v", err)
	}
	resp, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{
		Model: "marengo3.0",
		Input: json.RawMessage(`"a person riding a bicycle"`),
	})
	if err != nil {
		t.Fatalf("live CreateEmbedding error: %v", err)
	}
	var vec []float64
	_ = json.Unmarshal(resp.Data[0].Embedding, &vec)
	if len(vec) != 512 {
		t.Errorf("Marengo embedding dim = %d, want 512", len(vec))
	}
}
