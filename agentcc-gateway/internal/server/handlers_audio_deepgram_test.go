package server

import (
	"bufio"
	"bytes"
	"encoding/base64"
	"encoding/json"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/testhttp"
)

func newDeepgramAudioTestServer(t *testing.T, upstream http.HandlerFunc) *Server {
	t.Helper()
	fakeDeepgram := testhttp.NewServer(upstream)
	t.Cleanup(fakeDeepgram.Close)

	autoDiscoverOff := false
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:      "internal-service",
		Key:       "sk-deepgram-audio",
		Owner:     "org-1",
		KeyType:   "internal",
		Providers: []string{"deepgram"},
	}}
	cfg.Providers["deepgram"] = config.ProviderConfig{
		BaseURL:      "http://deepgram.test",
		APIKey:       "platform-deepgram-key",
		APIFormat:    "deepgram",
		Models:       []string{"nova-3", "aura", "aura-2"},
		AutoDiscover: &autoDiscoverOff,
		DialContext:  fakeDeepgram.DialContext,
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry() error = %v", err)
	}
	t.Cleanup(func() { _ = registry.Close() })

	db := testModelDBPtr()
	keyStore := auth.NewKeyStore(cfg.Auth)
	cost := costplugin.New(true, db.Load, nil, nil)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), cost)
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, db, nil, nil)
	cost.SetPriceTables(srv.PriceTableName)
	srv.ready.Store(true)
	return srv
}

func buildMultipartAudioRequest(t *testing.T, path, model, filename string, audioBytes []byte) *http.Request {
	t.Helper()
	var body bytes.Buffer
	writer := multipart.NewWriter(&body)

	part, err := writer.CreateFormFile("file", filename)
	if err != nil {
		t.Fatalf("creating multipart file: %v", err)
	}
	if _, err := part.Write(audioBytes); err != nil {
		t.Fatalf("writing audio bytes: %v", err)
	}
	if err := writer.WriteField("model", model); err != nil {
		t.Fatalf("writing model field: %v", err)
	}
	if err := writer.Close(); err != nil {
		t.Fatalf("closing multipart writer: %v", err)
	}

	req := httptest.NewRequest(http.MethodPost, path, &body)
	req.Header.Set("Authorization", "Bearer sk-deepgram-audio")
	req.Header.Set("Content-Type", writer.FormDataContentType())
	return req
}

func TestDeepgramAudioTranscriptionMetersDurationAndCost(t *testing.T) {
	mp3Bytes := []byte("ID3-non-wav-mp3-bytes")
	var gotPath, gotModel, gotAuth string

	srv := newDeepgramAudioTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		gotModel = r.URL.Query().Get("model")
		gotAuth = r.Header.Get("Authorization")
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"metadata":{"duration":60},"results":{"channels":[{"alternatives":[{"transcript":"hello from deepgram"}]}]}}`)
	})

	req := buildMultipartAudioRequest(t, "/v1/audio/transcriptions", "deepgram/nova-3", "sample.mp3", mp3Bytes)
	recorder := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(recorder, req)

	if recorder.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d: %s", recorder.Code, http.StatusOK, recorder.Body.String())
	}
	if gotPath != "/v1/listen" {
		t.Errorf("upstream path = %q, want /v1/listen", gotPath)
	}
	if gotModel != "nova-3" {
		t.Errorf("upstream model = %q, want nova-3", gotModel)
	}
	if gotAuth != "Token platform-deepgram-key" {
		t.Errorf("upstream auth = %q, want Token platform-deepgram-key", gotAuth)
	}

	var parsed struct {
		Text string `json:"text"`
	}
	if err := json.Unmarshal(recorder.Body.Bytes(), &parsed); err != nil {
		t.Fatalf("unmarshaling transcription response: %v", err)
	}
	if parsed.Text != "hello from deepgram" {
		t.Errorf("text = %q, want %q", parsed.Text, "hello from deepgram")
	}

	if gotCost := recorder.Header().Get("x-agentcc-cost"); gotCost != "0.004300" {
		t.Errorf("x-agentcc-cost = %q, want %q", gotCost, "0.004300")
	}
}

func TestDeepgramAudioSpeechReturnsUpstreamAudio(t *testing.T) {
	expectedAudio := []byte("fake-mp3-output-bytes")
	var gotPath, gotModel, gotEncoding, gotAuth string

	srv := newDeepgramAudioTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		gotModel = r.URL.Query().Get("model")
		gotEncoding = r.URL.Query().Get("encoding")
		gotAuth = r.Header.Get("Authorization")
		w.Header().Set("Content-Type", "audio/mpeg")
		_, _ = w.Write(expectedAudio)
	})

	req := httptest.NewRequest(http.MethodPost, "/v1/audio/speech", strings.NewReader(`{"model":"deepgram/aura-2","voice":"thalia-en","input":"hi"}`))
	req.Header.Set("Authorization", "Bearer sk-deepgram-audio")
	req.Header.Set("Content-Type", "application/json")
	recorder := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(recorder, req)

	if recorder.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d: %s", recorder.Code, http.StatusOK, recorder.Body.String())
	}
	if gotPath != "/v1/speak" {
		t.Errorf("upstream path = %q, want /v1/speak", gotPath)
	}
	if gotModel != "aura-2-thalia-en" {
		t.Errorf("upstream model = %q, want aura-2-thalia-en", gotModel)
	}
	if gotEncoding != "mp3" {
		t.Errorf("upstream encoding = %q, want mp3", gotEncoding)
	}
	if gotAuth != "Token platform-deepgram-key" {
		t.Errorf("upstream auth = %q, want Token platform-deepgram-key", gotAuth)
	}
	if gotCT := recorder.Header().Get("Content-Type"); gotCT != "audio/mpeg" {
		t.Errorf("Content-Type = %q, want audio/mpeg", gotCT)
	}
	if !bytes.Equal(recorder.Body.Bytes(), expectedAudio) {
		t.Errorf("body = %q, want %q", recorder.Body.String(), string(expectedAudio))
	}
}

func TestDeepgramAudioSpeechStreamFlushesFirstChunkBeforeUpstreamEnds(t *testing.T) {
	firstChunk := []byte("first-streamed-mp3-chunk")
	secondChunk := []byte("second-streamed-mp3-chunk")
	releaseSecondChunk := make(chan struct{})
	var releaseOnce sync.Once
	releaseUpstream := func() {
		releaseOnce.Do(func() { close(releaseSecondChunk) })
	}
	t.Cleanup(releaseUpstream)

	srv := newDeepgramAudioTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header()["Content-Type"] = nil
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(firstChunk)
		if flusher, ok := w.(http.Flusher); ok {
			flusher.Flush()
		}
		<-releaseSecondChunk
		_, _ = w.Write(secondChunk)
	})

	gatewayServer := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(gatewayServer.Close)

	req, err := http.NewRequest(
		http.MethodPost,
		gatewayServer.URL+"/v1/audio/speech/stream",
		strings.NewReader(`{"model":"deepgram/aura-2","voice":"thalia-en","input":"stream test"}`),
	)
	if err != nil {
		t.Fatalf("creating stream request: %v", err)
	}
	req.Header.Set("Authorization", "Bearer sk-deepgram-audio")
	req.Header.Set("Content-Type", "application/json")

	resp, err := gatewayServer.Client().Do(req)
	if err != nil {
		t.Fatalf("POST /v1/audio/speech/stream error = %v", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(resp.Body)
		t.Fatalf("status = %d, want 200: %s", resp.StatusCode, string(body))
	}

	reader := bufio.NewReader(resp.Body)
	readNextChunk := func() models.AudioStreamChunk {
		t.Helper()
		for {
			line, err := reader.ReadString('\n')
			if err != nil {
				t.Fatalf("reading SSE stream: %v", err)
			}
			line = strings.TrimSpace(line)
			if !strings.HasPrefix(line, "data: ") {
				continue
			}
			payload := strings.TrimPrefix(line, "data: ")
			var chunk models.AudioStreamChunk
			if err := json.Unmarshal([]byte(payload), &chunk); err != nil {
				t.Fatalf("unmarshaling SSE chunk %q: %v", payload, err)
			}
			return chunk
		}
	}

	chunk1 := readNextChunk()
	if chunk1.ContentType != "audio/mpeg" {
		t.Errorf("first SSE chunk content_type = %q, want audio/mpeg", chunk1.ContentType)
	}
	decoded1, err := base64.StdEncoding.DecodeString(chunk1.Data)
	if err != nil {
		t.Fatalf("decoding first SSE chunk: %v", err)
	}
	if !bytes.Equal(decoded1, firstChunk) {
		t.Errorf("first SSE chunk bytes = %q, want %q", string(decoded1), string(firstChunk))
	}

	releaseUpstream()

	chunk2 := readNextChunk()
	decoded2, err := base64.StdEncoding.DecodeString(chunk2.Data)
	if err != nil {
		t.Fatalf("decoding second SSE chunk: %v", err)
	}
	if !bytes.Equal(decoded2, secondChunk) {
		t.Errorf("second SSE chunk bytes = %q, want %q", string(decoded2), string(secondChunk))
	}

	doneChunk := readNextChunk()
	if !doneChunk.Done {
		t.Errorf("final SSE chunk done = %v, want true", doneChunk.Done)
	}
}

func TestDeepgramAudioTranslationReturnsNotImplemented(t *testing.T) {
	srv := newDeepgramAudioTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		t.Error("upstream must not be called for unsupported translation")
		w.WriteHeader(http.StatusOK)
	})

	req := buildMultipartAudioRequest(t, "/v1/audio/translations", "deepgram/nova-3", "sample.mp3", []byte("ID3-mp3"))
	recorder := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(recorder, req)

	if recorder.Code != http.StatusNotImplemented {
		t.Fatalf("status = %d, want %d: %s", recorder.Code, http.StatusNotImplemented, recorder.Body.String())
	}

	var errResp struct {
		Error struct {
			Code string `json:"code"`
		} `json:"error"`
	}
	if err := json.Unmarshal(recorder.Body.Bytes(), &errResp); err != nil {
		t.Fatalf("unmarshaling error response: %v", err)
	}
	if errResp.Error.Code != "not_supported" {
		t.Errorf("error.code = %q, want %q", errResp.Error.Code, "not_supported")
	}
}

func TestDeepgramAudioSpeechEmitsCharacterCostHeader(t *testing.T) {
	srv := newDeepgramAudioTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "audio/mpeg")
		_, _ = w.Write([]byte("fake-mp3"))
	})

	input100 := strings.Repeat("a", 100)
	for _, tc := range []struct {
		model    string
		voice    string
		wantCost string
	}{
		{"deepgram/aura", "asteria-en", "0.001500"},
		{"deepgram/aura-2", "thalia-en", "0.003000"},
	} {
		t.Run(tc.model, func(t *testing.T) {
			body := `{"model":"` + tc.model + `","voice":"` + tc.voice + `","input":"` + input100 + `"}`
			req := httptest.NewRequest(http.MethodPost, "/v1/audio/speech", strings.NewReader(body))
			req.Header.Set("Authorization", "Bearer sk-deepgram-audio")
			req.Header.Set("Content-Type", "application/json")
			rec := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(rec, req)

			if rec.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200: %s", rec.Code, rec.Body.String())
			}
			if got := rec.Header().Get("x-agentcc-cost"); got != tc.wantCost {
				t.Fatalf("x-agentcc-cost = %q, want %q", got, tc.wantCost)
			}
		})
	}
}
