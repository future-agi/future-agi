package openai

import (
	"context"
	"encoding/json"
	"io"
	"mime"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// newTestProvider creates a provider pointing at the given test server.
func newTestProvider(t *testing.T, serverURL string) *Provider {
	t.Helper()
	p, err := New("test-openai", config.ProviderConfig{
		BaseURL: serverURL,
		APIKey:  "test-key",
	})
	if err != nil {
		t.Fatalf("New() error: %v", err)
	}
	return p
}

// ─────────────────────────────────────────────────────────────
// CreateImage tests
// ─────────────────────────────────────────────────────────────

func TestCreateImage_Success(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Verify request.
		if r.Method != "POST" {
			t.Errorf("method = %s, want POST", r.Method)
		}
		if r.URL.Path != "/v1/images/generations" {
			t.Errorf("path = %s, want /v1/images/generations", r.URL.Path)
		}
		if got := r.Header.Get("Authorization"); got != "Bearer test-key" {
			t.Errorf("auth = %q, want %q", got, "Bearer test-key")
		}
		if got := r.Header.Get("Content-Type"); got != "application/json" {
			t.Errorf("content-type = %q, want application/json", got)
		}

		// Verify body.
		var req models.ImageRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Fatalf("decode request body: %v", err)
		}
		if req.Model != "dall-e-3" {
			t.Errorf("model = %q, want dall-e-3", req.Model)
		}
		if req.Prompt != "a cat on a roof" {
			t.Errorf("prompt = %q, want %q", req.Prompt, "a cat on a roof")
		}

		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(models.ImageResponse{
			Created: 1234567890,
			Data: []models.ImageData{
				{URL: "https://example.com/image.png", RevisedPrompt: "a tabby cat on a roof"},
			},
		})
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	resp, err := p.CreateImage(context.Background(), &models.ImageRequest{
		Model:  "dall-e-3",
		Prompt: "a cat on a roof",
		Size:   "1024x1024",
	})
	if err != nil {
		t.Fatalf("CreateImage error: %v", err)
	}
	if len(resp.Data) != 1 {
		t.Fatalf("data length = %d, want 1", len(resp.Data))
	}
	if resp.Data[0].URL != "https://example.com/image.png" {
		t.Errorf("url = %q, want %q", resp.Data[0].URL, "https://example.com/image.png")
	}
	if resp.Data[0].RevisedPrompt != "a tabby cat on a roof" {
		t.Errorf("revised_prompt = %q, want %q", resp.Data[0].RevisedPrompt, "a tabby cat on a roof")
	}
}

func TestCreateImage_ModelPrefixPreserved(t *testing.T) {
	var receivedModel string
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req models.ImageRequest
		json.NewDecoder(r.Body).Decode(&req)
		receivedModel = req.Model
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(models.ImageResponse{Created: 1, Data: []models.ImageData{{URL: "https://example.com/img.png"}}})
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	_, err := p.CreateImage(context.Background(), &models.ImageRequest{
		Model:  "openai/dall-e-3",
		Prompt: "test",
	})
	if err != nil {
		t.Fatalf("CreateImage error: %v", err)
	}
	if receivedModel != "openai/dall-e-3" {
		t.Errorf("model sent to upstream = %q, want %q", receivedModel, "openai/dall-e-3")
	}
}

func TestCreateImage_ProviderError(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(models.ErrorResponse{
			Error: models.ErrorDetail{
				Type:    "invalid_request_error",
				Message: "invalid size",
			},
		})
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	_, err := p.CreateImage(context.Background(), &models.ImageRequest{
		Model:  "dall-e-3",
		Prompt: "test",
		Size:   "999x999",
	})
	if err == nil {
		t.Fatal("expected error, got nil")
	}
	apiErr, ok := err.(*models.APIError)
	if !ok {
		t.Fatalf("expected *models.APIError, got %T", err)
	}
	if apiErr.Message != "invalid size" {
		t.Errorf("message = %q, want %q", apiErr.Message, "invalid size")
	}
}

func TestCreateImage_ContextCanceled(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Simulate slow server.
		<-r.Context().Done()
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	ctx, cancel := context.WithCancel(context.Background())
	cancel() // cancel immediately

	_, err := p.CreateImage(ctx, &models.ImageRequest{
		Model:  "dall-e-3",
		Prompt: "test",
	})
	if err == nil {
		t.Fatal("expected error, got nil")
	}
}

func TestCreateImage_B64Response(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(models.ImageResponse{
			Created: 1,
			Data:    []models.ImageData{{B64JSON: "iVBORw0KGgoAAAANS..."}},
		})
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	resp, err := p.CreateImage(context.Background(), &models.ImageRequest{
		Model:          "dall-e-3",
		Prompt:         "test",
		ResponseFormat: "b64_json",
	})
	if err != nil {
		t.Fatalf("CreateImage error: %v", err)
	}
	if resp.Data[0].B64JSON != "iVBORw0KGgoAAAANS..." {
		t.Errorf("b64_json = %q, want non-empty", resp.Data[0].B64JSON)
	}
}

func TestCreateImage_MultipleImages(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(models.ImageResponse{
			Created: 1,
			Data: []models.ImageData{
				{URL: "https://example.com/1.png"},
				{URL: "https://example.com/2.png"},
			},
		})
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	n := 2
	resp, err := p.CreateImage(context.Background(), &models.ImageRequest{
		Model:  "dall-e-2",
		Prompt: "test",
		N:      &n,
	})
	if err != nil {
		t.Fatalf("CreateImage error: %v", err)
	}
	if len(resp.Data) != 2 {
		t.Errorf("data length = %d, want 2", len(resp.Data))
	}
}

// ─────────────────────────────────────────────────────────────
// CreateSpeech tests
// ─────────────────────────────────────────────────────────────

func TestCreateSpeech_Success(t *testing.T) {
	audioData := "fake-audio-bytes"
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" {
			t.Errorf("method = %s, want POST", r.Method)
		}
		if r.URL.Path != "/v1/audio/speech" {
			t.Errorf("path = %s, want /v1/audio/speech", r.URL.Path)
		}
		if got := r.Header.Get("Authorization"); got != "Bearer test-key" {
			t.Errorf("auth = %q, want %q", got, "Bearer test-key")
		}

		var req models.SpeechRequest
		json.NewDecoder(r.Body).Decode(&req)
		if req.Model != "tts-1" {
			t.Errorf("model = %q, want tts-1", req.Model)
		}
		if req.Voice != "alloy" {
			t.Errorf("voice = %q, want alloy", req.Voice)
		}

		w.Header().Set("Content-Type", "audio/mpeg")
		w.Write([]byte(audioData))
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	body, contentType, err := p.CreateSpeech(context.Background(), &models.SpeechRequest{
		Model: "tts-1",
		Input: "Hello world",
		Voice: "alloy",
	})
	if err != nil {
		t.Fatalf("CreateSpeech error: %v", err)
	}
	defer body.Close()

	if contentType != "audio/mpeg" {
		t.Errorf("content-type = %q, want audio/mpeg", contentType)
	}

	data, err := io.ReadAll(body)
	if err != nil {
		t.Fatalf("ReadAll error: %v", err)
	}
	if string(data) != audioData {
		t.Errorf("audio data = %q, want %q", string(data), audioData)
	}
}

func TestCreateSpeech_ModelPrefixPreserved(t *testing.T) {
	var receivedModel string
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req models.SpeechRequest
		json.NewDecoder(r.Body).Decode(&req)
		receivedModel = req.Model
		w.Header().Set("Content-Type", "audio/mpeg")
		w.Write([]byte("audio"))
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	body, _, err := p.CreateSpeech(context.Background(), &models.SpeechRequest{
		Model: "openai/tts-1-hd",
		Input: "test",
		Voice: "nova",
	})
	if err != nil {
		t.Fatalf("CreateSpeech error: %v", err)
	}
	body.Close()

	if receivedModel != "openai/tts-1-hd" {
		t.Errorf("model sent = %q, want openai/tts-1-hd", receivedModel)
	}
}

func TestCreateSpeech_DefaultContentType(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Explicitly clear Content-Type to simulate missing header.
		w.Header()["Content-Type"] = nil
		w.WriteHeader(http.StatusOK)
		w.Write([]byte("audio"))
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	body, contentType, err := p.CreateSpeech(context.Background(), &models.SpeechRequest{
		Model: "tts-1",
		Input: "test",
		Voice: "alloy",
	})
	if err != nil {
		t.Fatalf("CreateSpeech error: %v", err)
	}
	defer body.Close()

	if contentType != "audio/mpeg" {
		t.Errorf("content-type = %q, want default audio/mpeg", contentType)
	}
}

func TestCreateSpeech_ProviderError(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(models.ErrorResponse{
			Error: models.ErrorDetail{
				Type:    "invalid_request_error",
				Message: "invalid voice",
			},
		})
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	_, _, err := p.CreateSpeech(context.Background(), &models.SpeechRequest{
		Model: "tts-1",
		Input: "test",
		Voice: "bad",
	})
	if err == nil {
		t.Fatal("expected error, got nil")
	}
	apiErr, ok := err.(*models.APIError)
	if !ok {
		t.Fatalf("expected *models.APIError, got %T", err)
	}
	if apiErr.Message != "invalid voice" {
		t.Errorf("message = %q, want %q", apiErr.Message, "invalid voice")
	}
}

func TestCreateSpeech_SemaphoreReleasedOnClose(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "audio/mpeg")
		w.Write([]byte("audio"))
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)

	// Fill semaphore to 1 below capacity, then make a speech call.
	// After closing the body, semaphore should be released.
	body, _, err := p.CreateSpeech(context.Background(), &models.SpeechRequest{
		Model: "tts-1",
		Input: "test",
		Voice: "alloy",
	})
	if err != nil {
		t.Fatalf("CreateSpeech error: %v", err)
	}

	// Semaphore slot is held (not released via defer since speech streams).
	// Verify by checking semaphore length.
	if p.slots.InFlight() != 1 {
		t.Errorf("semaphore occupied = %d, want 1", p.slots.InFlight())
	}

	body.Close()

	// After close, semaphore should be released.
	if p.slots.InFlight() != 0 {
		t.Errorf("semaphore after close = %d, want 0", p.slots.InFlight())
	}
}

func TestCreateSpeech_SemaphoreReleasedOnError(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
		w.Write([]byte(`{"error":{"message":"server error"}}`))
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	_, _, err := p.CreateSpeech(context.Background(), &models.SpeechRequest{
		Model: "tts-1",
		Input: "test",
		Voice: "alloy",
	})
	if err == nil {
		t.Fatal("expected error, got nil")
	}

	// Semaphore should be released on error path.
	if p.slots.InFlight() != 0 {
		t.Errorf("semaphore after error = %d, want 0", p.slots.InFlight())
	}
}

// ─────────────────────────────────────────────────────────────
// CreateTranscription tests
// ─────────────────────────────────────────────────────────────

func TestCreateTranscription_Success(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" {
			t.Errorf("method = %s, want POST", r.Method)
		}
		if r.URL.Path != "/v1/audio/transcriptions" {
			t.Errorf("path = %s, want /v1/audio/transcriptions", r.URL.Path)
		}
		if got := r.Header.Get("Authorization"); got != "Bearer test-key" {
			t.Errorf("auth = %q, want %q", got, "Bearer test-key")
		}

		// Verify multipart form data.
		mediaType, params, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
		if err != nil {
			t.Fatalf("parse content-type: %v", err)
		}
		if !strings.HasPrefix(mediaType, "multipart/") {
			t.Fatalf("content-type = %q, want multipart/*", mediaType)
		}

		mr := multipart.NewReader(r.Body, params["boundary"])

		fields := make(map[string]string)
		var fileContent []byte
		var fileName string

		for {
			part, err := mr.NextPart()
			if err == io.EOF {
				break
			}
			if err != nil {
				t.Fatalf("reading multipart: %v", err)
			}
			name := part.FormName()
			if name == "file" {
				fileName = part.FileName()
				fileContent, _ = io.ReadAll(part)
			} else {
				data, _ := io.ReadAll(part)
				fields[name] = string(data)
			}
			part.Close()
		}

		if fileName != "recording.wav" {
			t.Errorf("filename = %q, want recording.wav", fileName)
		}
		if string(fileContent) != "fake-audio" {
			t.Errorf("file content = %q, want fake-audio", string(fileContent))
		}
		if fields["model"] != "whisper-1" {
			t.Errorf("model = %q, want whisper-1", fields["model"])
		}
		if fields["language"] != "en" {
			t.Errorf("language = %q, want en", fields["language"])
		}

		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(models.TranscriptionResponse{Text: "hello world"})
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	resp, err := p.CreateTranscription(context.Background(), &models.TranscriptionRequest{
		Model:    "whisper-1",
		FileData: []byte("fake-audio"),
		FileName: "recording.wav",
		Language: "en",
	})
	if err != nil {
		t.Fatalf("CreateTranscription error: %v", err)
	}
	if resp.Text != "hello world" {
		t.Errorf("text = %q, want %q", resp.Text, "hello world")
	}
}

func TestCreateTranscription_ModelPrefixPreserved(t *testing.T) {
	var receivedModel string
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mediaType, params, _ := mime.ParseMediaType(r.Header.Get("Content-Type"))
		if strings.HasPrefix(mediaType, "multipart/") {
			mr := multipart.NewReader(r.Body, params["boundary"])
			for {
				part, err := mr.NextPart()
				if err != nil {
					break
				}
				if part.FormName() == "model" {
					data, _ := io.ReadAll(part)
					receivedModel = string(data)
				}
				part.Close()
			}
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(models.TranscriptionResponse{Text: "ok"})
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	_, err := p.CreateTranscription(context.Background(), &models.TranscriptionRequest{
		Model:    "openai/whisper-1",
		FileData: []byte("audio"),
		FileName: "test.wav",
	})
	if err != nil {
		t.Fatalf("CreateTranscription error: %v", err)
	}
	if receivedModel != "openai/whisper-1" {
		t.Errorf("model = %q, want openai/whisper-1", receivedModel)
	}
}

func TestCreateTranscription_DefaultFileName(t *testing.T) {
	var gotFileName string
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, params, _ := mime.ParseMediaType(r.Header.Get("Content-Type"))
		mr := multipart.NewReader(r.Body, params["boundary"])
		for {
			part, err := mr.NextPart()
			if err != nil {
				break
			}
			if part.FormName() == "file" {
				gotFileName = part.FileName()
			}
			part.Close()
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(models.TranscriptionResponse{Text: "ok"})
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	_, err := p.CreateTranscription(context.Background(), &models.TranscriptionRequest{
		Model:    "whisper-1",
		FileData: []byte("audio"),
		// No FileName — should default to "audio.wav".
	})
	if err != nil {
		t.Fatalf("CreateTranscription error: %v", err)
	}
	if gotFileName != "audio.wav" {
		t.Errorf("filename = %q, want audio.wav", gotFileName)
	}
}

func TestCreateTranscription_OptionalFields(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, params, _ := mime.ParseMediaType(r.Header.Get("Content-Type"))
		mr := multipart.NewReader(r.Body, params["boundary"])
		fields := make(map[string]string)
		for {
			part, err := mr.NextPart()
			if err != nil {
				break
			}
			if part.FormName() != "file" {
				data, _ := io.ReadAll(part)
				fields[part.FormName()] = string(data)
			}
			part.Close()
		}

		if fields["response_format"] != "verbose_json" {
			t.Errorf("response_format = %q, want verbose_json", fields["response_format"])
		}
		if fields["temperature"] != "0.5" {
			t.Errorf("temperature = %q, want 0.5", fields["temperature"])
		}

		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(models.TranscriptionResponse{Text: "ok"})
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	temp := 0.5
	_, err := p.CreateTranscription(context.Background(), &models.TranscriptionRequest{
		Model:          "whisper-1",
		FileData:       []byte("audio"),
		FileName:       "test.mp3",
		ResponseFormat: "verbose_json",
		Temperature:    &temp,
	})
	if err != nil {
		t.Fatalf("CreateTranscription error: %v", err)
	}
}

func TestCreateTranscription_OmitsEmptyOptionalFields(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, params, _ := mime.ParseMediaType(r.Header.Get("Content-Type"))
		mr := multipart.NewReader(r.Body, params["boundary"])
		fields := make(map[string]string)
		for {
			part, err := mr.NextPart()
			if err != nil {
				break
			}
			if part.FormName() != "file" {
				data, _ := io.ReadAll(part)
				fields[part.FormName()] = string(data)
			}
			part.Close()
		}

		// Only "model" should be present (no language, response_format, temperature).
		if _, ok := fields["language"]; ok {
			t.Error("language field should be omitted when empty")
		}
		if _, ok := fields["response_format"]; ok {
			t.Error("response_format field should be omitted when empty")
		}
		if _, ok := fields["temperature"]; ok {
			t.Error("temperature field should be omitted when nil")
		}

		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(models.TranscriptionResponse{Text: "ok"})
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	_, err := p.CreateTranscription(context.Background(), &models.TranscriptionRequest{
		Model:    "whisper-1",
		FileData: []byte("audio"),
		FileName: "test.wav",
	})
	if err != nil {
		t.Fatalf("CreateTranscription error: %v", err)
	}
}

func TestCreateTranscription_ProviderError(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(models.ErrorResponse{
			Error: models.ErrorDetail{
				Type:    "invalid_request_error",
				Message: "invalid audio format",
			},
		})
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	_, err := p.CreateTranscription(context.Background(), &models.TranscriptionRequest{
		Model:    "whisper-1",
		FileData: []byte("not-audio"),
		FileName: "bad.txt",
	})
	if err == nil {
		t.Fatal("expected error, got nil")
	}
	apiErr, ok := err.(*models.APIError)
	if !ok {
		t.Fatalf("expected *models.APIError, got %T", err)
	}
	if apiErr.Message != "invalid audio format" {
		t.Errorf("message = %q, want %q", apiErr.Message, "invalid audio format")
	}
}

// ─────────────────────────────────────────────────────────────
// ChatCompletion basic tests
// ─────────────────────────────────────────────────────────────

func TestChatCompletion_Success(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" {
			t.Errorf("method = %s, want POST", r.Method)
		}
		if r.URL.Path != "/v1/chat/completions" {
			t.Errorf("path = %s, want /v1/chat/completions", r.URL.Path)
		}

		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(models.ChatCompletionResponse{
			ID:    "chatcmpl-123",
			Model: "gpt-4o",
			Choices: []models.Choice{
				{
					Index: 0,
					Message: models.Message{
						Role:    "assistant",
						Content: json.RawMessage(`"Hello!"`),
					},
					FinishReason: "stop",
				},
			},
		})
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	resp, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model: "gpt-4o",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
	})
	if err != nil {
		t.Fatalf("ChatCompletion error: %v", err)
	}
	if resp.ID != "chatcmpl-123" {
		t.Errorf("id = %q, want chatcmpl-123", resp.ID)
	}
	if len(resp.Choices) != 1 {
		t.Fatalf("choices = %d, want 1", len(resp.Choices))
	}
	if string(resp.Choices[0].Message.Content) != `"Hello!"` {
		t.Errorf("content = %s, want %q", resp.Choices[0].Message.Content, `"Hello!"`)
	}
}

func TestChatCompletion_BaseURLWithVersionSuffix(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/chat/completions" {
			t.Errorf("path = %s, want /v1/chat/completions", r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(models.ChatCompletionResponse{
			ID:      "chatcmpl-vllm",
			Choices: []models.Choice{{Message: models.Message{Content: json.RawMessage(`"ok"`)}}},
		})
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL+"/v1/")
	resp, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "meta-llama/Llama-3.1-8B-Instruct",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"Hi"`)}},
	})
	if err != nil {
		t.Fatalf("ChatCompletion error: %v", err)
	}
	if resp.ID != "chatcmpl-vllm" {
		t.Errorf("id = %q, want chatcmpl-vllm", resp.ID)
	}
}

func TestChatCompletion_ModelPassedThrough(t *testing.T) {
	// Upstream Groq, Together, Fireworks etc. use slash-prefixed model IDs
	// natively (groq/compound-mini, meta-llama/…, accounts/fireworks/…), so
	// the provider must pass req.Model through untouched.
	cases := []string{
		"gpt-4o",
		"groq/compound-mini",
		"meta-llama/llama-4-scout-17b-16e-instruct",
		"openai/gpt-oss-120b",
	}
	for _, model := range cases {
		t.Run(model, func(t *testing.T) {
			var receivedModel string
			ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var req models.ChatCompletionRequest
				json.NewDecoder(r.Body).Decode(&req)
				receivedModel = req.Model
				w.Header().Set("Content-Type", "application/json")
				json.NewEncoder(w).Encode(models.ChatCompletionResponse{ID: "1", Choices: []models.Choice{{Message: models.Message{Content: json.RawMessage(`"ok"`)}}}})
			}))
			defer ts.Close()

			p := newTestProvider(t, ts.URL)
			_, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model:    model,
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"Hi"`)}},
			})
			if err != nil {
				t.Fatalf("error: %v", err)
			}
			if receivedModel != model {
				t.Errorf("model = %q, want %q", receivedModel, model)
			}
		})
	}
}

func TestResolveModelName(t *testing.T) {
	// resolveModelName is now a pass-through: upstream OpenAI-compat providers
	// (Groq, Together, Fireworks, …) use slash-prefixed model IDs natively,
	// so we never strip. See comment on resolveModelName.
	tests := []struct {
		input string
		want  string
	}{
		{"gpt-4o", "gpt-4o"},
		{"openai/gpt-4o", "openai/gpt-4o"},
		{"anthropic/claude-3-opus", "anthropic/claude-3-opus"},
		{"groq/compound-mini", "groq/compound-mini"},
		{"meta-llama/llama-4-scout-17b-16e-instruct", "meta-llama/llama-4-scout-17b-16e-instruct"},
		{"accounts/fireworks/models/llama-v3p1-70b-instruct", "accounts/fireworks/models/llama-v3p1-70b-instruct"},
		{"/leading-slash", "/leading-slash"},
		{"no-prefix", "no-prefix"},
	}
	for _, tc := range tests {
		got := resolveModelName(tc.input)
		if got != tc.want {
			t.Errorf("resolveModelName(%q) = %q, want %q", tc.input, got, tc.want)
		}
	}
}

func TestNewProvider_Defaults(t *testing.T) {
	p, err := New("test", config.ProviderConfig{
		BaseURL: "https://api.openai.com",
		APIKey:  "sk-test",
	})
	if err != nil {
		t.Fatalf("New error: %v", err)
	}
	if p.id != "test" {
		t.Errorf("id = %q, want test", p.id)
	}
	if p.baseURL != "https://api.openai.com" {
		t.Errorf("baseURL = %q, want https://api.openai.com", p.baseURL)
	}
	if p.slots.Cap() != 1024 {
		t.Errorf("semaphore cap = %d, want 1024", p.slots.Cap())
	}
}

// ─────────────────────────────────────────────────────────────
// CreateEmbedding tests
// ─────────────────────────────────────────────────────────────

func TestCreateEmbedding_Success(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" {
			t.Errorf("method = %s, want POST", r.Method)
		}
		if r.URL.Path != "/v1/embeddings" {
			t.Errorf("path = %s, want /v1/embeddings", r.URL.Path)
		}
		if got := r.Header.Get("Authorization"); got != "Bearer test-key" {
			t.Errorf("auth = %q, want %q", got, "Bearer test-key")
		}

		var req models.EmbeddingRequest
		json.NewDecoder(r.Body).Decode(&req)
		if req.Model != "text-embedding-3-small" {
			t.Errorf("model = %q, want text-embedding-3-small", req.Model)
		}

		w.Header().Set("Content-Type", "application/json")
		w.Write([]byte(`{"object":"list","data":[{"object":"embedding","index":0,"embedding":[0.1,0.2,0.3]}],"model":"text-embedding-3-small","usage":{"prompt_tokens":5,"total_tokens":5}}`))
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	resp, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{
		Model: "text-embedding-3-small",
		Input: json.RawMessage(`"hello world"`),
	})
	if err != nil {
		t.Fatalf("CreateEmbedding error: %v", err)
	}
	if resp.Object != "list" {
		t.Errorf("object = %q, want list", resp.Object)
	}
	if len(resp.Data) != 1 {
		t.Fatalf("data length = %d, want 1", len(resp.Data))
	}
	if resp.Data[0].Index != 0 {
		t.Errorf("index = %d, want 0", resp.Data[0].Index)
	}
	if resp.Usage == nil || resp.Usage.PromptTokens != 5 {
		t.Errorf("usage.prompt_tokens = %v, want 5", resp.Usage)
	}
}

func TestCreateEmbedding_ModelPrefixPreserved(t *testing.T) {
	var receivedModel string
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req models.EmbeddingRequest
		json.NewDecoder(r.Body).Decode(&req)
		receivedModel = req.Model
		w.Header().Set("Content-Type", "application/json")
		w.Write([]byte(`{"object":"list","data":[],"model":"m","usage":{"prompt_tokens":0,"total_tokens":0}}`))
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	_, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{
		Model: "openai/text-embedding-3-large",
		Input: json.RawMessage(`"test"`),
	})
	if err != nil {
		t.Fatalf("error: %v", err)
	}
	if receivedModel != "openai/text-embedding-3-large" {
		t.Errorf("model = %q, want openai/text-embedding-3-large", receivedModel)
	}
}

func TestCreateEmbedding_ArrayInput(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Write([]byte(`{"object":"list","data":[{"object":"embedding","index":0,"embedding":[0.1]},{"object":"embedding","index":1,"embedding":[0.2]}],"model":"m","usage":{"prompt_tokens":2,"total_tokens":2}}`))
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	resp, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{
		Model: "text-embedding-3-small",
		Input: json.RawMessage(`["hello","world"]`),
	})
	if err != nil {
		t.Fatalf("error: %v", err)
	}
	if len(resp.Data) != 2 {
		t.Errorf("data length = %d, want 2", len(resp.Data))
	}
}

func TestCreateEmbedding_ProviderError(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		json.NewEncoder(w).Encode(models.ErrorResponse{
			Error: models.ErrorDetail{Type: "invalid_request_error", Message: "bad model"},
		})
	}))
	defer ts.Close()

	p := newTestProvider(t, ts.URL)
	_, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{
		Model: "bad-model",
		Input: json.RawMessage(`"test"`),
	})
	if err == nil {
		t.Fatal("expected error, got nil")
	}
	apiErr, ok := err.(*models.APIError)
	if !ok {
		t.Fatalf("expected *models.APIError, got %T", err)
	}
	if apiErr.Message != "bad model" {
		t.Errorf("message = %q, want %q", apiErr.Message, "bad model")
	}
}

func TestNewProvider_TrailingSlashStripped(t *testing.T) {
	p, err := New("test", config.ProviderConfig{
		BaseURL: "https://api.openai.com/",
		APIKey:  "sk-test",
	})
	if err != nil {
		t.Fatalf("New error: %v", err)
	}
	if p.baseURL != "https://api.openai.com" {
		t.Errorf("baseURL = %q, want no trailing slash", p.baseURL)
	}
}

// ─────────────────────────────────────────────────────────────
// max_tokens → max_completion_tokens normalization
// ─────────────────────────────────────────────────────────────

func TestIsOfficialAPI(t *testing.T) {
	tests := []struct {
		baseURL string
		want    bool
	}{
		{"https://api.openai.com", true},
		{"https://api.openai.com/v1", true},
		{"http://localhost:8000/v1", false},
		{"https://my-vllm.internal/v1", false},
		{"https://example.azure.com/openai", false},
		{"https://api.openai.com.evil.test/v1", false},
		{"https://eu.api.openai.com/v1", true},
		{"https://US.api.openai.com", true},
		{"https://ae.api.openai.com/v1", true},
		{"https://evil.api.openai.com/v1", false},
		{"https://eu.api.openai.com.evil.test/v1", false},
		{"https://x.eu.api.openai.com/v1", false},
		{"https://euapi.openai.com/v1", false},
		{"https://.api.openai.com/v1", false},
		{"", false},
	}
	for _, tt := range tests {
		if got := isOfficialAPI(tt.baseURL); got != tt.want {
			t.Errorf("isOfficialAPI(%q) = %v, want %v", tt.baseURL, got, tt.want)
		}
	}
}

func intPtr(i int) *int { return &i }

// captureBody starts a server that records the raw JSON body it receives.
func captureBody(t *testing.T, got *map[string]any, sse bool) *httptest.Server {
	t.Helper()
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if err := json.NewDecoder(r.Body).Decode(got); err != nil {
			t.Errorf("decoding request body: %v", err)
		}
		if sse {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: [DONE]\n\n"))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(models.ChatCompletionResponse{ID: "chatcmpl-1", Model: "m"})
	}))
}

func TestNormalizeMaxTokens(t *testing.T) {
	tests := []struct {
		name        string
		officialAPI bool
		req         models.ChatCompletionRequest
		wantMCT     any // expected max_completion_tokens (nil = key absent)
		wantMax     any // expected max_tokens (nil = key absent)
	}{
		{
			name:        "official API rewrites max_tokens",
			officialAPI: true,
			req:         models.ChatCompletionRequest{Model: "gpt-5.4", MaxTokens: intPtr(64)},
			wantMCT:     float64(64),
			wantMax:     nil,
		},
		{
			// Model-agnostic by design: every official-API model accepts
			// max_completion_tokens, so non-reasoning models are rewritten too.
			name:        "official API rewrites for non-reasoning models too",
			officialAPI: true,
			req:         models.ChatCompletionRequest{Model: "gpt-4o", MaxTokens: intPtr(64)},
			wantMCT:     float64(64),
			wantMax:     nil,
		},
		{
			// Both set is a 400 upstream; the client's explicit value wins.
			name:        "both set keeps max_completion_tokens and drops max_tokens",
			officialAPI: true,
			req:         models.ChatCompletionRequest{Model: "gpt-5.4", MaxTokens: intPtr(64), MaxCompletionTokens: intPtr(128)},
			wantMCT:     float64(128),
			wantMax:     nil,
		},
		{
			name:        "official API with neither set adds neither",
			officialAPI: true,
			req:         models.ChatCompletionRequest{Model: "gpt-5.4"},
			wantMCT:     nil,
			wantMax:     nil,
		},
		{
			// vLLM/Ollama and friends only understand max_tokens.
			name:        "non-official upstream passes max_tokens through untouched",
			officialAPI: false,
			req:         models.ChatCompletionRequest{Model: "gpt-5.4", MaxTokens: intPtr(64)},
			wantMCT:     nil,
			wantMax:     float64(64),
		},
	}

	for _, tt := range tests {
		for _, streaming := range []bool{false, true} {
			name := tt.name
			if streaming {
				name += " (streaming)"
			}
			t.Run(name, func(t *testing.T) {
				var got map[string]any
				ts := captureBody(t, &got, streaming)
				defer ts.Close()

				p := newTestProvider(t, ts.URL)
				p.openAIAPI = tt.officialAPI

				req := tt.req
				req.Messages = []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}

				if streaming {
					chunks, errs := p.StreamChatCompletion(context.Background(), &req)
					for chunks != nil || errs != nil {
						select {
						case _, ok := <-chunks:
							if !ok {
								chunks = nil
							}
						case _, ok := <-errs:
							if !ok {
								errs = nil
							}
						}
					}
				} else if _, err := p.ChatCompletion(context.Background(), &req); err != nil {
					t.Fatalf("ChatCompletion() error: %v", err)
				}

				if got["max_completion_tokens"] != tt.wantMCT {
					t.Errorf("max_completion_tokens = %v, want %v", got["max_completion_tokens"], tt.wantMCT)
				}
				if got["max_tokens"] != tt.wantMax {
					t.Errorf("max_tokens = %v, want %v", got["max_tokens"], tt.wantMax)
				}

				// The caller's request must survive untouched — the cache plugin
				// hashes it, so mutating it would poison cache keys.
				if tt.req.MaxTokens != nil && req.MaxTokens == nil {
					t.Error("caller's request was mutated: MaxTokens cleared")
				}
			})
		}
	}
}

func TestParseProviderError_ModelLevel403WithNumericCode(t *testing.T) {
	// OpenRouter returns HTTP 403 with a numeric error.code for model-level
	// policy refusals (e.g. "Model ... is banned"). It must stay HTTP 403
	// permission_error and preserve the provider message rather than falling
	// back to 502 or misreporting the provider API key as invalid.
	body := []byte(`{"error":{"message":"Model openai/restricted-model is banned for this region","code":403}}`)
	apiErr := parseProviderError(http.StatusForbidden, body)
	if apiErr.Status != http.StatusForbidden {
		t.Fatalf("Status = %d, want %d", apiErr.Status, http.StatusForbidden)
	}
	if apiErr.Type != models.ErrTypePermission {
		t.Fatalf("Type = %q, want %q", apiErr.Type, models.ErrTypePermission)
	}
	if apiErr.Code != "403" {
		t.Fatalf("Code = %q, want %q", apiErr.Code, "403")
	}
	if !strings.Contains(apiErr.Message, "is banned") {
		t.Fatalf("Message = %q, want model ban detail preserved", apiErr.Message)
	}
	if strings.Contains(strings.ToLower(apiErr.Message), "api key") {
		t.Fatalf("Message = %q, must not blame provider API key", apiErr.Message)
	}
}

func TestParseProviderError_StringAndMissingCode(t *testing.T) {
	t.Run("401 preserves authentication type", func(t *testing.T) {
		body := []byte(`{"error":{"message":"Incorrect API key provided","code":"invalid_api_key"}}`)
		apiErr := parseProviderError(http.StatusUnauthorized, body)
		if apiErr.Status != http.StatusUnauthorized || apiErr.Type != models.ErrTypeAuthentication || apiErr.Code != "invalid_api_key" {
			t.Fatalf("got %+v", apiErr)
		}
	})

	t.Run("403 without code defaults to permission_denied", func(t *testing.T) {
		body := []byte(`{"error":{"message":"Access to model denied by upstream policy"}}`)
		apiErr := parseProviderError(http.StatusForbidden, body)
		if apiErr.Status != http.StatusForbidden || apiErr.Type != models.ErrTypePermission || apiErr.Code != "permission_denied" {
			t.Fatalf("got %+v", apiErr)
		}
	})
}
