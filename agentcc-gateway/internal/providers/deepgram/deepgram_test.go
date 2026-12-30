package deepgram

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/testhttp"
)

func newTestProvider(t *testing.T, handler http.HandlerFunc, modifyConfig ...func(*config.ProviderConfig)) *Provider {
	t.Helper()
	srv := testhttp.NewServer(handler)
	t.Cleanup(srv.Close)

	cfg := config.ProviderConfig{
		BaseURL:     "http://deepgram.test",
		APIKey:      "k",
		APIFormat:   vendorDeepgram,
		DialContext: srv.DialContext,
	}
	for _, fn := range modifyConfig {
		fn(&cfg)
	}

	provider, err := New("deepgram", cfg)
	if err != nil {
		t.Fatalf("New() error = %v", err)
	}
	t.Cleanup(func() { _ = provider.Close() })
	return provider
}

func TestCreateTranscriptionSendsTheUploadAndReturnsOpenAIText(t *testing.T) {
	uploadBytes := []byte("ID3-fake-mp3-audio-payload")

	cases := []struct {
		name         string
		requestModel string
		language     string
	}{
		{name: "prefixed model", requestModel: "deepgram/nova-3"},
		{name: "bare model", requestModel: "nova-3"},
		{name: "with language", requestModel: "deepgram/nova-3", language: "es"},
	}

	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			var gotMethod, gotPath, gotModel, gotSmartFormat, gotLanguage, gotAuth, gotContentType string
			var gotBody []byte

			provider := newTestProvider(t, func(w http.ResponseWriter, r *http.Request) {
				gotMethod = r.Method
				gotPath = r.URL.Path
				gotModel = r.URL.Query().Get("model")
				gotSmartFormat = r.URL.Query().Get("smart_format")
				gotLanguage = r.URL.Query().Get("language")
				gotAuth = r.Header.Get("Authorization")
				gotContentType = r.Header.Get("Content-Type")
				gotBody, _ = io.ReadAll(r.Body)

				w.Header().Set("Content-Type", contentTypeJSON)
				_, _ = io.WriteString(w, `{"metadata":{"duration":12.5},"results":{"channels":[{"alternatives":[{"transcript":"hello world"}]}]}}`)
			})

			resp, err := provider.CreateTranscription(context.Background(), &models.TranscriptionRequest{
				Model:    testCase.requestModel,
				FileData: uploadBytes,
				FileName: "clip.mp3",
				Language: testCase.language,
			})
			if err != nil {
				t.Fatalf("CreateTranscription() error = %v", err)
			}

			if gotMethod != http.MethodPost {
				t.Errorf("method = %q, want %q", gotMethod, http.MethodPost)
			}
			if gotPath != listenPath {
				t.Errorf("path = %q, want %q", gotPath, listenPath)
			}
			if gotModel != "nova-3" {
				t.Errorf("query model = %q, want %q", gotModel, "nova-3")
			}
			if gotSmartFormat != "true" {
				t.Errorf("query smart_format = %q, want %q", gotSmartFormat, "true")
			}
			if gotLanguage != testCase.language {
				t.Errorf("query language = %q, want %q", gotLanguage, testCase.language)
			}
			if gotAuth != "Token k" {
				t.Errorf("Authorization = %q, want %q", gotAuth, "Token k")
			}
			if gotContentType != contentTypeOctetStream {
				t.Errorf("Content-Type = %q, want %q", gotContentType, contentTypeOctetStream)
			}
			if string(gotBody) != string(uploadBytes) {
				t.Errorf("body = %q, want %q", string(gotBody), string(uploadBytes))
			}

			if resp.Text != "hello world" {
				t.Errorf("Text = %q, want %q", resp.Text, "hello world")
			}
			if string(resp.Body) != `{"text":"hello world"}` {
				t.Errorf("Body = %q, want %q", string(resp.Body), `{"text":"hello world"}`)
			}
			if resp.ContentType != contentTypeJSON {
				t.Errorf("ContentType = %q, want %q", resp.ContentType, contentTypeJSON)
			}
			if resp.AudioSeconds != 12.5 {
				t.Errorf("AudioSeconds = %v, want %v", resp.AudioSeconds, 12.5)
			}
		})
	}
}

func TestCreateTranscriptionTextFormat(t *testing.T) {
	provider := newTestProvider(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", contentTypeJSON)
		_, _ = io.WriteString(w, `{"metadata":{"duration":4.25},"results":{"channels":[{"alternatives":[{"transcript":"hello world"}]}]}}`)
	})

	resp, err := provider.CreateTranscription(context.Background(), &models.TranscriptionRequest{
		Model:          "deepgram/nova-3",
		FileData:       []byte("audio"),
		ResponseFormat: transcriptText,
	})
	if err != nil {
		t.Fatalf("CreateTranscription() error = %v", err)
	}

	if resp.Text != "hello world" {
		t.Errorf("Text = %q, want %q", resp.Text, "hello world")
	}
	if string(resp.Body) != "hello world" {
		t.Errorf("Body = %q, want %q", string(resp.Body), "hello world")
	}
	if resp.ContentType != contentTypeText {
		t.Errorf("ContentType = %q, want %q", resp.ContentType, contentTypeText)
	}
	if resp.AudioSeconds != 4.25 {
		t.Errorf("AudioSeconds = %v, want %v", resp.AudioSeconds, 4.25)
	}
}

func TestCreateTranscriptionRejectsFormatsDeepgramCannotProduce(t *testing.T) {
	var upstreamHits atomic.Int32
	provider := newTestProvider(t, func(w http.ResponseWriter, r *http.Request) {
		upstreamHits.Add(1)
		w.WriteHeader(http.StatusOK)
	})

	for _, responseFormat := range []string{"verbose_json", "srt", "vtt", "xml"} {
		t.Run(responseFormat, func(t *testing.T) {
			_, err := provider.CreateTranscription(context.Background(), &models.TranscriptionRequest{
				Model:          "deepgram/nova-3",
				FileData:       []byte("audio"),
				ResponseFormat: responseFormat,
			})
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("error = %v, want *models.APIError", err)
			}
			if apiErr.Status != http.StatusBadRequest {
				t.Errorf("Status = %d, want %d", apiErr.Status, http.StatusBadRequest)
			}
			if apiErr.Code != errCodeUnsupportedResponseFormat {
				t.Errorf("Code = %q, want %q", apiErr.Code, errCodeUnsupportedResponseFormat)
			}
		})
	}

	if hits := upstreamHits.Load(); hits != 0 {
		t.Errorf("upstream hits = %d, want 0", hits)
	}
}

func TestCreateTranscriptionWithoutAlternativesIsAnUpstreamError(t *testing.T) {
	t.Run("no channels returns 502", func(t *testing.T) {
		provider := newTestProvider(t, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", contentTypeJSON)
			_, _ = io.WriteString(w, `{"results":{"channels":[]}}`)
		})

		_, err := provider.CreateTranscription(context.Background(), &models.TranscriptionRequest{
			Model:    "deepgram/nova-3",
			FileData: []byte("audio"),
		})
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) {
			t.Fatalf("error = %v, want *models.APIError", err)
		}
		if apiErr.Status != http.StatusBadGateway {
			t.Errorf("Status = %d, want %d", apiErr.Status, http.StatusBadGateway)
		}
	})

	t.Run("no alternatives returns 502", func(t *testing.T) {
		provider := newTestProvider(t, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", contentTypeJSON)
			_, _ = io.WriteString(w, `{"results":{"channels":[{"alternatives":[]}]}}`)
		})

		_, err := provider.CreateTranscription(context.Background(), &models.TranscriptionRequest{
			Model:    "deepgram/nova-3",
			FileData: []byte("audio"),
		})
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) {
			t.Fatalf("error = %v, want *models.APIError", err)
		}
		if apiErr.Status != http.StatusBadGateway {
			t.Errorf("Status = %d, want %d", apiErr.Status, http.StatusBadGateway)
		}
	})

	t.Run("empty transcript is valid silence", func(t *testing.T) {
		provider := newTestProvider(t, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", contentTypeJSON)
			_, _ = io.WriteString(w, `{"metadata":{"duration":1.5},"results":{"channels":[{"alternatives":[{"transcript":""}]}]}}`)
		})

		resp, err := provider.CreateTranscription(context.Background(), &models.TranscriptionRequest{
			Model:    "deepgram/nova-3",
			FileData: []byte("silence"),
		})
		if err != nil {
			t.Fatalf("CreateTranscription() error = %v", err)
		}
		if resp.Text != "" {
			t.Errorf("Text = %q, want empty string", resp.Text)
		}
		if string(resp.Body) != `{"text":""}` {
			t.Errorf("Body = %q, want %q", string(resp.Body), `{"text":""}`)
		}
		if resp.AudioSeconds != 1.5 {
			t.Errorf("AudioSeconds = %v, want %v", resp.AudioSeconds, 1.5)
		}
	})
}

func TestCreateSpeechMapsVoiceAndFormat(t *testing.T) {
	speedValue := 1.2

	formatCases := []struct {
		name           string
		responseFormat string
		wantEncoding   string
		wantContainer  string
		upstreamCT     string
		speed          *float64
		wantSpeed      string
		requestModel   string
		requestVoice   string
		wantModel      string
	}{
		{name: "default mp3", responseFormat: "", wantEncoding: "mp3", upstreamCT: "audio/mpeg", requestModel: "deepgram/aura-2", requestVoice: "thalia-en", wantModel: "aura-2-thalia-en"},
		{name: "explicit mp3", responseFormat: "mp3", wantEncoding: "mp3", upstreamCT: "audio/mpeg", requestModel: "deepgram/aura-2", requestVoice: "thalia-en", wantModel: "aura-2-thalia-en"},
		{name: "wav", responseFormat: "wav", wantEncoding: "linear16", wantContainer: "wav", upstreamCT: "audio/wav", requestModel: "deepgram/aura-2", requestVoice: "thalia-en", wantModel: "aura-2-thalia-en"},
		{name: "pcm", responseFormat: "pcm", wantEncoding: "linear16", wantContainer: "none", upstreamCT: "application/octet-stream", requestModel: "deepgram/aura-2", requestVoice: "thalia-en", wantModel: "aura-2-thalia-en"},
		{name: "opus", responseFormat: "opus", wantEncoding: "opus", upstreamCT: "audio/opus", requestModel: "deepgram/aura-2", requestVoice: "thalia-en", wantModel: "aura-2-thalia-en"},
		{name: "aac", responseFormat: "aac", wantEncoding: "aac", upstreamCT: "audio/aac", requestModel: "deepgram/aura-2", requestVoice: "thalia-en", wantModel: "aura-2-thalia-en"},
		{name: "flac", responseFormat: "flac", wantEncoding: "flac", upstreamCT: "audio/flac", requestModel: "deepgram/aura-2", requestVoice: "thalia-en", wantModel: "aura-2-thalia-en"},
		{name: "with speed", responseFormat: "mp3", wantEncoding: "mp3", upstreamCT: "audio/mpeg", speed: &speedValue, wantSpeed: "1.2", requestModel: "deepgram/aura-2", requestVoice: "thalia-en", wantModel: "aura-2-thalia-en"},
		{name: "voice already in model", responseFormat: "mp3", wantEncoding: "mp3", upstreamCT: "audio/mpeg", requestModel: "deepgram/aura-2-thalia-en", requestVoice: "thalia-en", wantModel: "aura-2-thalia-en"},
		{name: "empty voice avoids trailing dash", responseFormat: "mp3", wantEncoding: "mp3", upstreamCT: "audio/mpeg", requestModel: "deepgram/aura-2", requestVoice: "", wantModel: "aura-2"},
	}

	for _, testCase := range formatCases {
		t.Run(testCase.name, func(t *testing.T) {
			upstreamAudio := []byte("synthesized-audio-" + testCase.name)
			var gotMethod, gotPath, gotModel, gotEncoding, gotContainer, gotSpeed, gotAuth, gotContentType string
			var gotBody []byte

			provider := newTestProvider(t, func(w http.ResponseWriter, r *http.Request) {
				gotMethod = r.Method
				gotPath = r.URL.Path
				gotModel = r.URL.Query().Get("model")
				gotEncoding = r.URL.Query().Get("encoding")
				gotContainer = r.URL.Query().Get("container")
				gotSpeed = r.URL.Query().Get("speed")
				gotAuth = r.Header.Get("Authorization")
				gotContentType = r.Header.Get("Content-Type")
				gotBody, _ = io.ReadAll(r.Body)

				w.Header().Set("Content-Type", testCase.upstreamCT)
				_, _ = w.Write(upstreamAudio)
			})

			stream, contentType, err := provider.CreateSpeech(context.Background(), &models.SpeechRequest{
				Model:          testCase.requestModel,
				Voice:          testCase.requestVoice,
				Input:          "hello deepgram",
				ResponseFormat: testCase.responseFormat,
				Speed:          testCase.speed,
			})
			if err != nil {
				t.Fatalf("CreateSpeech() error = %v", err)
			}
			defer stream.Close()

			audioBytes, err := io.ReadAll(stream)
			if err != nil {
				t.Fatalf("reading speech stream: %v", err)
			}

			if gotMethod != http.MethodPost {
				t.Errorf("method = %q, want %q", gotMethod, http.MethodPost)
			}
			if gotPath != speakPath {
				t.Errorf("path = %q, want %q", gotPath, speakPath)
			}
			if gotModel != testCase.wantModel {
				t.Errorf("query model = %q, want %q", gotModel, testCase.wantModel)
			}
			if gotEncoding != testCase.wantEncoding {
				t.Errorf("query encoding = %q, want %q", gotEncoding, testCase.wantEncoding)
			}
			if gotContainer != testCase.wantContainer {
				t.Errorf("query container = %q, want %q", gotContainer, testCase.wantContainer)
			}
			if gotSpeed != testCase.wantSpeed {
				t.Errorf("query speed = %q, want %q", gotSpeed, testCase.wantSpeed)
			}
			if gotAuth != "Token k" {
				t.Errorf("Authorization = %q, want %q", gotAuth, "Token k")
			}
			if gotContentType != contentTypeJSON {
				t.Errorf("Content-Type = %q, want %q", gotContentType, contentTypeJSON)
			}

			var decoded speakRequest
			if err := json.Unmarshal(gotBody, &decoded); err != nil {
				t.Fatalf("unmarshaling upstream request body: %v", err)
			}
			if decoded.Text != "hello deepgram" {
				t.Errorf("upstream text = %q, want %q", decoded.Text, "hello deepgram")
			}

			if contentType != testCase.upstreamCT {
				t.Errorf("returned ContentType = %q, want %q", contentType, testCase.upstreamCT)
			}
			if string(audioBytes) != string(upstreamAudio) {
				t.Errorf("audio bytes = %q, want %q", string(audioBytes), string(upstreamAudio))
			}
		})
	}
}

func TestCreateSpeechRejectsUnsupportedFormat(t *testing.T) {
	var upstreamHits atomic.Int32
	provider := newTestProvider(t, func(w http.ResponseWriter, r *http.Request) {
		upstreamHits.Add(1)
		w.WriteHeader(http.StatusOK)
	})

	_, _, err := provider.CreateSpeech(context.Background(), &models.SpeechRequest{
		Model:          "deepgram/aura-2",
		Voice:          "thalia-en",
		Input:          "hello",
		ResponseFormat: "ogg",
	})
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("error = %v, want *models.APIError", err)
	}
	if apiErr.Status != http.StatusBadRequest {
		t.Errorf("Status = %d, want %d", apiErr.Status, http.StatusBadRequest)
	}
	if apiErr.Code != errCodeUnsupportedResponseFormat {
		t.Errorf("Code = %q, want %q", apiErr.Code, errCodeUnsupportedResponseFormat)
	}
	if hits := upstreamHits.Load(); hits != 0 {
		t.Errorf("upstream hits = %d, want 0", hits)
	}
}

func TestCreateSpeechStreamsBeforeUpstreamEndsAndReleasesSemaphoreOnce(t *testing.T) {
	firstChunk := []byte("first-audio-chunk")
	secondChunk := []byte("second-audio-chunk")
	releaseSecondChunk := make(chan struct{})
	var releaseOnce sync.Once
	releaseUpstream := func() {
		releaseOnce.Do(func() { close(releaseSecondChunk) })
	}

	provider := newTestProvider(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", defaultSpeechContentType)
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(firstChunk)
		if flusher, ok := w.(http.Flusher); ok {
			flusher.Flush()
		}
		<-releaseSecondChunk
		_, _ = w.Write(secondChunk)
	}, func(cfg *config.ProviderConfig) {
		cfg.MaxConcurrent = 1
	})
	t.Cleanup(releaseUpstream)

	stream, contentType, err := provider.CreateSpeech(context.Background(), &models.SpeechRequest{
		Model: "deepgram/aura-2",
		Voice: "thalia-en",
		Input: "stream me",
	})
	if err != nil {
		t.Fatalf("CreateSpeech() error = %v", err)
	}
	if contentType != defaultSpeechContentType {
		t.Errorf("contentType = %q, want %q", contentType, defaultSpeechContentType)
	}
	if occupied := len(provider.semaphore); occupied != 1 {
		t.Errorf("semaphore occupied while open = %d, want 1", occupied)
	}

	receivedFirst := make([]byte, len(firstChunk))
	if _, err := io.ReadFull(stream, receivedFirst); err != nil {
		t.Fatalf("reading first streamed chunk before upstream finished: %v", err)
	}
	if string(receivedFirst) != string(firstChunk) {
		t.Errorf("first chunk = %q, want %q", string(receivedFirst), string(firstChunk))
	}

	releaseUpstream()

	receivedRest, err := io.ReadAll(stream)
	if err != nil {
		t.Fatalf("reading remaining speech stream: %v", err)
	}
	if string(receivedRest) != string(secondChunk) {
		t.Errorf("second chunk = %q, want %q", string(receivedRest), string(secondChunk))
	}

	if err := stream.Close(); err != nil {
		t.Fatalf("first Close() error = %v", err)
	}
	if occupied := len(provider.semaphore); occupied != 0 {
		t.Errorf("semaphore occupied after Close() = %d, want 0", occupied)
	}

	if err := stream.Close(); err != nil {
		t.Fatalf("second Close() error = %v", err)
	}
	if occupied := len(provider.semaphore); occupied != 0 {
		t.Errorf("semaphore occupied after second Close() = %d, want 0", occupied)
	}
}

func TestCreateSpeechDefaultsEmptyContentTypeToAudioMPEG(t *testing.T) {
	provider := newTestProvider(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header()["Content-Type"] = nil
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("mp3-bytes"))
	})

	stream, contentType, err := provider.CreateSpeech(context.Background(), &models.SpeechRequest{
		Model: "deepgram/aura-2",
		Voice: "thalia-en",
		Input: "hello",
	})
	if err != nil {
		t.Fatalf("CreateSpeech() error = %v", err)
	}
	defer stream.Close()

	if contentType != defaultSpeechContentType {
		t.Errorf("contentType = %q, want %q", contentType, defaultSpeechContentType)
	}
}

func TestCreateSpeechReleasesSemaphoreOnError(t *testing.T) {
	provider := newTestProvider(t, func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = io.WriteString(w, `{"err_code":"INTERNAL","err_msg":"upstream failed"}`)
	}, func(cfg *config.ProviderConfig) {
		cfg.MaxConcurrent = 1
	})

	_, _, err := provider.CreateSpeech(context.Background(), &models.SpeechRequest{
		Model: "deepgram/aura-2",
		Voice: "thalia-en",
		Input: "hello",
	})
	if err == nil {
		t.Fatal("CreateSpeech() error = nil, want error")
	}
	if occupied := len(provider.semaphore); occupied != 0 {
		t.Errorf("semaphore occupied after error = %d, want 0", occupied)
	}
}

func TestUpstreamErrorsKeepStatusAndHideTheKey(t *testing.T) {
	const secretKey = "dg-super-secret-key-987654"

	cases := []struct {
		name           string
		upstreamStatus int
		upstreamBody   string
		wantStatus     int
		wantType       string
		wantMessage    string
		wantSubstring  string
	}{
		{
			name:           "401 auth error",
			upstreamStatus: http.StatusUnauthorized,
			upstreamBody:   `{"err_code":"INVALID_AUTH","err_msg":"Invalid credentials.","request_id":"req-1"}`,
			wantStatus:     http.StatusUnauthorized,
			wantType:       models.ErrTypeAuthentication,
			wantMessage:    "Invalid credentials.",
		},
		{
			name:           "403 permission error",
			upstreamStatus: http.StatusForbidden,
			upstreamBody:   `{"err_code":"FORBIDDEN","err_msg":"Project access denied.","request_id":"req-2"}`,
			wantStatus:     http.StatusForbidden,
			wantType:       models.ErrTypePermission,
			wantMessage:    "Project access denied.",
		},
		{
			name:           "404 not found",
			upstreamStatus: http.StatusNotFound,
			upstreamBody:   `{"err_code":"NOT_FOUND","err_msg":"Model not found.","request_id":"req-3"}`,
			wantStatus:     http.StatusNotFound,
			wantType:       models.ErrTypeNotFound,
			wantMessage:    "Model not found.",
		},
		{
			name:           "429 rate limit",
			upstreamStatus: http.StatusTooManyRequests,
			upstreamBody:   `{"err_code":"TOO_MANY_REQUESTS","err_msg":"Rate limit exceeded.","request_id":"req-4"}`,
			wantStatus:     http.StatusTooManyRequests,
			wantType:       models.ErrTypeRateLimit,
			wantMessage:    "Rate limit exceeded.",
		},
		{
			name:           "500 maps to 502",
			upstreamStatus: http.StatusInternalServerError,
			upstreamBody:   `{"err_code":"INTERNAL","err_msg":"Internal failure.","request_id":"req-5"}`,
			wantStatus:     http.StatusBadGateway,
			wantType:       models.ErrTypeUpstream,
			wantMessage:    "Internal failure.",
		},
		{
			name:           "unparseable body",
			upstreamStatus: http.StatusBadGateway,
			upstreamBody:   "<html>502 Bad Gateway</html>",
			wantStatus:     http.StatusBadGateway,
			wantType:       models.ErrTypeUpstream,
			wantSubstring:  "deepgram error (HTTP 502): <html>502 Bad Gateway</html>",
		},
	}

	for _, testCase := range cases {
		t.Run("transcription/"+testCase.name, func(t *testing.T) {
			provider := newTestProvider(t, func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(testCase.upstreamStatus)
				_, _ = io.WriteString(w, testCase.upstreamBody)
			}, func(cfg *config.ProviderConfig) {
				cfg.APIKey = secretKey
			})

			_, err := provider.CreateTranscription(context.Background(), &models.TranscriptionRequest{
				Model:    "deepgram/nova-3",
				FileData: []byte("audio"),
			})
			assertUpstreamError(t, err, testCase.wantStatus, testCase.wantType, testCase.wantMessage, testCase.wantSubstring, secretKey)
		})

		t.Run("speech/"+testCase.name, func(t *testing.T) {
			provider := newTestProvider(t, func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(testCase.upstreamStatus)
				_, _ = io.WriteString(w, testCase.upstreamBody)
			}, func(cfg *config.ProviderConfig) {
				cfg.APIKey = secretKey
			})

			_, _, err := provider.CreateSpeech(context.Background(), &models.SpeechRequest{
				Model: "deepgram/aura-2",
				Voice: "thalia-en",
				Input: "hello",
			})
			assertUpstreamError(t, err, testCase.wantStatus, testCase.wantType, testCase.wantMessage, testCase.wantSubstring, secretKey)
		})
	}
}

func assertUpstreamError(t *testing.T, err error, wantStatus int, wantType, wantMessage, wantSubstring, secretKey string) {
	t.Helper()
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("error = %v, want *models.APIError", err)
	}
	if apiErr.Status != wantStatus {
		t.Errorf("Status = %d, want %d", apiErr.Status, wantStatus)
	}
	if apiErr.Type != wantType {
		t.Errorf("Type = %q, want %q", apiErr.Type, wantType)
	}
	if wantMessage != "" && apiErr.Message != wantMessage {
		t.Errorf("Message = %q, want %q", apiErr.Message, wantMessage)
	}
	if wantSubstring != "" && !strings.Contains(apiErr.Message, wantSubstring) {
		t.Errorf("Message = %q, want substring %q", apiErr.Message, wantSubstring)
	}
	if strings.Contains(apiErr.Error(), secretKey) || strings.Contains(apiErr.Message, secretKey) {
		t.Errorf("error leaked secret key: %q", apiErr.Error())
	}
}

func TestRequestTimeoutIsAGatewayTimeout(t *testing.T) {
	release := make(chan struct{})
	provider := newTestProvider(t, func(w http.ResponseWriter, r *http.Request) {
		<-release
	}, func(cfg *config.ProviderConfig) {
		cfg.DefaultTimeout = 50 * time.Millisecond
	})
	t.Cleanup(func() { close(release) })

	if provider.ClientTimeout() != 50*time.Millisecond {
		t.Fatalf("ClientTimeout() = %v, want 50ms", provider.ClientTimeout())
	}

	t.Run("transcription", func(t *testing.T) {
		_, err := provider.CreateTranscription(context.Background(), &models.TranscriptionRequest{
			Model:    "deepgram/nova-3",
			FileData: []byte("audio"),
		})
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) {
			t.Fatalf("error = %v, want *models.APIError", err)
		}
		if apiErr.Status != http.StatusGatewayTimeout {
			t.Errorf("Status = %d, want %d", apiErr.Status, http.StatusGatewayTimeout)
		}
	})

	t.Run("speech", func(t *testing.T) {
		_, _, err := provider.CreateSpeech(context.Background(), &models.SpeechRequest{
			Model: "deepgram/aura-2",
			Voice: "thalia-en",
			Input: "hello",
		})
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) {
			t.Fatalf("error = %v, want *models.APIError", err)
		}
		if apiErr.Status != http.StatusGatewayTimeout {
			t.Errorf("Status = %d, want %d", apiErr.Status, http.StatusGatewayTimeout)
		}
	})
}

func TestNewRequiresAnAPIKey(t *testing.T) {
	_, err := New("deepgram", config.ProviderConfig{
		BaseURL: "http://deepgram.test",
	})
	if err == nil {
		t.Fatal("New() with empty APIKey returned nil error, want error")
	}
	if !strings.Contains(err.Error(), "api_key is required") {
		t.Errorf("New() error = %q, want api_key is required", err.Error())
	}
}

func TestNewDefaultsEmptyBaseURLToDeepgram(t *testing.T) {
	var mu sync.Mutex
	var gotHosts []string
	var gotPaths []string

	tlsServer := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		gotHosts = append(gotHosts, r.Host)
		gotPaths = append(gotPaths, r.URL.Path)
		mu.Unlock()
		switch r.URL.Path {
		case listenPath:
			w.Header().Set("Content-Type", contentTypeJSON)
			_, _ = io.WriteString(w, `{"metadata":{"duration":1.0},"results":{"channels":[{"alternatives":[{"transcript":"default host"}]}]}}`)
		case speakPath:
			w.Header().Set("Content-Type", defaultSpeechContentType)
			_, _ = w.Write([]byte("audio-bytes"))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer tlsServer.Close()

	var dialedAddrs []string
	provider, err := New("deepgram", config.ProviderConfig{
		APIKey: "k",
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			mu.Lock()
			dialedAddrs = append(dialedAddrs, addr)
			mu.Unlock()
			var dialer net.Dialer
			return dialer.DialContext(ctx, network, tlsServer.Listener.Addr().String())
		},
	})
	if err != nil {
		t.Fatalf("New() error = %v", err)
	}
	defer provider.Close()

	if provider.BaseURL() != "https://api.deepgram.com" {
		t.Fatalf("BaseURL() = %q, want https://api.deepgram.com", provider.BaseURL())
	}
	provider.httpClient.Transport.(interface{ Unwrap() http.RoundTripper }).Unwrap().(*http.Transport).TLSClientConfig = &tls.Config{InsecureSkipVerify: true}

	transcription, err := provider.CreateTranscription(context.Background(), &models.TranscriptionRequest{
		Model:    "deepgram/nova-3",
		FileData: []byte("audio"),
	})
	if err != nil {
		t.Fatalf("CreateTranscription() error = %v", err)
	}
	if transcription.Text != "default host" {
		t.Errorf("Text = %q, want %q", transcription.Text, "default host")
	}

	stream, _, err := provider.CreateSpeech(context.Background(), &models.SpeechRequest{
		Model: "deepgram/aura-2",
		Voice: "thalia-en",
		Input: "hello",
	})
	if err != nil {
		t.Fatalf("CreateSpeech() error = %v", err)
	}
	_ = stream.Close()

	mu.Lock()
	defer mu.Unlock()
	if len(dialedAddrs) == 0 || dialedAddrs[0] != "api.deepgram.com:443" {
		t.Errorf("dialedAddrs = %v, want api.deepgram.com:443", dialedAddrs)
	}
	if strings.Join(gotHosts, ",") != "api.deepgram.com,api.deepgram.com" {
		t.Errorf("hosts = %v, want [api.deepgram.com api.deepgram.com]", gotHosts)
	}
	if strings.Join(gotPaths, ",") != "/v1/listen,/v1/speak" {
		t.Errorf("paths = %v, want [/v1/listen /v1/speak]", gotPaths)
	}
}

const redirectOrigin = "deepgram.test"

type redirectHop struct {
	scheme string
	host   string
	path   string
	auth   string
}

// redirectUpstream stands in for every host a redirect names. It records each address dialed and each request received.
type redirectUpstream struct {
	mu    sync.Mutex
	dials []string
	hops  []redirectHop
}

func (u *redirectUpstream) seen() ([]string, []redirectHop) {
	u.mu.Lock()
	defer u.mu.Unlock()
	return slices.Clone(u.dials), slices.Clone(u.hops)
}

// newRedirectProvider returns a provider at https://deepgram.test whose API paths redirect to location, or answer directly when it is empty. Port 80 is served over plain HTTP and every other port over TLS.
func newRedirectProvider(t *testing.T, status int, location string) (*Provider, *redirectUpstream) {
	t.Helper()
	upstream := &redirectUpstream{}
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		scheme := "http"
		if r.TLS != nil {
			scheme = "https"
		}
		upstream.mu.Lock()
		upstream.hops = append(upstream.hops, redirectHop{scheme: scheme, host: r.Host, path: r.URL.Path, auth: r.Header.Get("Authorization")})
		upstream.mu.Unlock()

		if location != "" && r.URL.Path != "/moved" {
			w.Header().Set("Location", location)
			w.WriteHeader(status)
			return
		}
		w.Header().Set("Content-Type", contentTypeJSON)
		_, _ = io.WriteString(w, `{"results":{"channels":[{"alternatives":[{"transcript":"hello world"}]}]}}`)
	})
	tlsServer := httptest.NewTLSServer(handler)
	t.Cleanup(tlsServer.Close)
	plainServer := httptest.NewServer(handler)
	t.Cleanup(plainServer.Close)

	provider, err := New("deepgram", config.ProviderConfig{
		BaseURL: "https://" + redirectOrigin,
		APIKey:  "k",
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			upstream.mu.Lock()
			upstream.dials = append(upstream.dials, addr)
			upstream.mu.Unlock()
			server := tlsServer
			if strings.HasSuffix(addr, ":80") {
				server = plainServer
			}
			var dialer net.Dialer
			return dialer.DialContext(ctx, network, server.Listener.Addr().String())
		},
	})
	if err != nil {
		t.Fatalf("New() error = %v", err)
	}
	t.Cleanup(func() { _ = provider.Close() })
	provider.httpClient.Transport.(interface{ Unwrap() http.RoundTripper }).Unwrap().(*http.Transport).TLSClientConfig = &tls.Config{InsecureSkipVerify: true}
	return provider, upstream
}

var redirectCalls = []struct {
	name string
	path string
	call func(provider *Provider) error
}{
	{name: "transcription", path: listenPath, call: func(provider *Provider) error {
		_, err := provider.CreateTranscription(context.Background(), &models.TranscriptionRequest{
			Model:    "deepgram/nova-3",
			FileData: []byte("audio"),
		})
		return err
	}},
	{name: "speech", path: speakPath, call: func(provider *Provider) error {
		stream, _, err := provider.CreateSpeech(context.Background(), &models.SpeechRequest{
			Model: "deepgram/aura-2",
			Voice: "thalia-en",
			Input: "hello",
		})
		if err != nil {
			return err
		}
		defer stream.Close()
		_, err = io.Copy(io.Discard, stream)
		return err
	}},
}

func TestUnsafeRedirectsAreRefused(t *testing.T) {
	cases := []struct {
		name     string
		status   int
		location string
	}{
		{name: "301 to http on the same host", status: http.StatusMovedPermanently, location: "http://deepgram.test/moved"},
		{name: "302 to http on the same host", status: http.StatusFound, location: "http://deepgram.test/moved"},
		{name: "303 to http on the same host", status: http.StatusSeeOther, location: "http://deepgram.test/moved"},
		{name: "307 to http on the same host", status: http.StatusTemporaryRedirect, location: "http://deepgram.test/moved"},
		{name: "308 to http on the same host", status: http.StatusPermanentRedirect, location: "http://deepgram.test/moved"},
		{name: "http on another host", status: http.StatusTemporaryRedirect, location: "http://speech.test/moved"},
		{name: "metadata address", status: http.StatusTemporaryRedirect, location: "https://169.254.169.254/moved"},
		{name: "loopback address", status: http.StatusTemporaryRedirect, location: "https://127.0.0.1/moved"},
		{name: "private address", status: http.StatusTemporaryRedirect, location: "https://10.0.0.5/moved"},
		{name: "userinfo in the URL", status: http.StatusTemporaryRedirect, location: "https://user:pass@deepgram.test/moved"},
	}

	for _, call := range redirectCalls {
		for _, testCase := range cases {
			t.Run(call.name+"/"+testCase.name, func(t *testing.T) {
				provider, upstream := newRedirectProvider(t, testCase.status, testCase.location)

				err := call.call(provider)
				var apiErr *models.APIError
				if !errors.As(err, &apiErr) {
					t.Fatalf("error = %v, want *models.APIError", err)
				}
				if apiErr.Status != http.StatusBadGateway {
					t.Errorf("Status = %d, want %d", apiErr.Status, http.StatusBadGateway)
				}

				dials, hops := upstream.seen()
				for _, addr := range dials {
					if addr != redirectOrigin+":443" {
						t.Errorf("dialed %q, want only %q", addr, redirectOrigin+":443")
					}
				}
				want := []redirectHop{{scheme: "https", host: redirectOrigin, path: call.path, auth: "Token k"}}
				if !slices.Equal(hops, want) {
					t.Errorf("requests = %+v, want %+v", hops, want)
				}
				if occupied := len(provider.semaphore); occupied != 0 {
					t.Errorf("semaphore occupied after refusal = %d, want 0", occupied)
				}
			})
		}
	}
}

func TestRedirectsSendTheKeyOnlyToTheConfiguredOrigin(t *testing.T) {
	cases := []struct {
		name     string
		location string
		target   []redirectHop
	}{
		{name: "no redirect"},
		{
			name:     "same origin",
			location: "https://deepgram.test/moved",
			target:   []redirectHop{{scheme: "https", host: "deepgram.test", path: "/moved", auth: "Token k"}},
		},
		{
			name:     "another port",
			location: "https://deepgram.test:8443/moved",
			target:   []redirectHop{{scheme: "https", host: "deepgram.test:8443", path: "/moved"}},
		},
		{
			name:     "subdomain",
			location: "https://eu.deepgram.test/moved",
			target:   []redirectHop{{scheme: "https", host: "eu.deepgram.test", path: "/moved"}},
		},
		{
			name:     "another host",
			location: "https://speech.test/moved",
			target:   []redirectHop{{scheme: "https", host: "speech.test", path: "/moved"}},
		},
	}

	for _, call := range redirectCalls {
		for _, testCase := range cases {
			t.Run(call.name+"/"+testCase.name, func(t *testing.T) {
				provider, upstream := newRedirectProvider(t, http.StatusTemporaryRedirect, testCase.location)

				if err := call.call(provider); err != nil {
					t.Fatalf("call error = %v", err)
				}

				_, hops := upstream.seen()
				want := append([]redirectHop{{scheme: "https", host: redirectOrigin, path: call.path, auth: "Token k"}}, testCase.target...)
				if !slices.Equal(hops, want) {
					t.Errorf("requests = %+v, want %+v", hops, want)
				}
			})
		}
	}
}
