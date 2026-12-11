package server

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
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
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	deepgramProviderID       = "deepgram"
	contentTypeAudioMPEG     = "audio/mpeg"
	contentTypeAudioWAV      = "audio/wav"
	contentTypeEventStream   = "text/event-stream"
	expectedNotSupportedCode = "not_supported"
)

type deepgramUpstreamCall struct {
	method      string
	path        string
	model       string
	encoding    string
	container   string
	smartFormat string
	authHeader  string
}

func newDeepgramOrgE2EServer(t *testing.T, adminToken string, platformProviders map[string]config.ProviderConfig) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Admin.Token = adminToken
	cfg.Providers = platformProviders

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry() error = %v", err)
	}
	t.Cleanup(func() { _ = registry.Close() })

	modelDB := testModelDBPtr()
	keyStore := auth.NewKeyStore(cfg.Auth)
	tenantStore := tenant.NewStore()
	cost := costplugin.New(true, modelDB.Load, nil, nil)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), cost)
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, modelDB, tenantStore, nil)
	t.Cleanup(srv.OrgProviderCache.EvictAll)
	cost.SetPriceTables(srv.ServedPriceTableName)
	srv.ready.Store(true)
	return srv
}

func adminJSONRequest(t *testing.T, srv *Server, adminToken, method, path, body string, wantStatus int) []byte {
	t.Helper()
	request := httptest.NewRequest(method, path, strings.NewReader(body))
	request.Header.Set("Authorization", "Bearer "+adminToken)
	request.Header.Set("Content-Type", "application/json")
	recorder := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(recorder, request)
	if recorder.Code != wantStatus {
		t.Fatalf("%s %s status = %d, want %d: %s", method, path, recorder.Code, wantStatus, recorder.Body.String())
	}
	return recorder.Body.Bytes()
}

func buildOrgMultipartAudioRequest(t *testing.T, apiKey, path, model, filename string, audioBytes []byte) *http.Request {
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

	request := httptest.NewRequest(http.MethodPost, path, &body)
	request.Header.Set("Authorization", "Bearer "+apiKey)
	request.Header.Set("Content-Type", writer.FormDataContentType())
	return request
}

func TestDeepgramOrgProviderAudioEndpointsEndToEnd(t *testing.T) {
	const (
		adminToken    = "test-deepgram-org-admin"
		orgID         = "org-deepgram-e2e"
		platformKey   = "platform-deepgram-key-must-never-be-sent"
		orgKeyFirst   = "org-deepgram-secret-key-v1"
		orgKeyRotated = "org-deepgram-secret-key-v2"
		expectedCost  = "0.004300"
		expectedText  = "hello from org deepgram"
	)
	expectedMP3 := []byte("ID3-org-speech-mp3-bytes")
	expectedWAV := []byte("RIFF-org-speech-wav-bytes")

	var mu sync.Mutex
	var calls []deepgramUpstreamCall
	snapshotCalls := func() []deepgramUpstreamCall {
		mu.Lock()
		defer mu.Unlock()
		copied := make([]deepgramUpstreamCall, len(calls))
		copy(copied, calls)
		return copied
	}

	fakeDeepgram := testhttp.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		query := r.URL.Query()
		mu.Lock()
		calls = append(calls, deepgramUpstreamCall{
			method:      r.Method,
			path:        r.URL.Path,
			model:       query.Get("model"),
			encoding:    query.Get("encoding"),
			container:   query.Get("container"),
			smartFormat: query.Get("smart_format"),
			authHeader:  r.Header.Get("Authorization"),
		})
		mu.Unlock()

		switch r.URL.Path {
		case "/v1/listen":
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"metadata":{"duration":60},"results":{"channels":[{"alternatives":[{"transcript":"`+expectedText+`"}]}]}}`)
		case "/v1/speak":
			if query.Get("container") == "wav" {
				w.Header().Set("Content-Type", contentTypeAudioWAV)
				_, _ = w.Write(expectedWAV)
				return
			}
			w.Header().Set("Content-Type", contentTypeAudioMPEG)
			_, _ = w.Write(expectedMP3)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	t.Cleanup(fakeDeepgram.Close)

	autoDiscoverOff := false
	srv := newDeepgramOrgE2EServer(t, adminToken, map[string]config.ProviderConfig{
		deepgramProviderID: {
			BaseURL:      "http://deepgram.test",
			APIKey:       platformKey,
			APIFormat:    deepgramProviderID,
			AutoDiscover: &autoDiscoverOff,
			DialContext:  fakeDeepgram.DialContext,
		},
	})

	keyResponseBody := adminJSONRequest(
		t,
		srv,
		adminToken,
		http.MethodPost,
		"/-/keys",
		`{"name":"deepgram-org-client","owner":"`+orgID+`","metadata":{"org_id":"`+orgID+`"}}`,
		http.StatusCreated,
	)
	var createdKey struct {
		Key string `json:"key"`
	}
	if err := json.Unmarshal(keyResponseBody, &createdKey); err != nil || createdKey.Key == "" {
		t.Fatalf("failed to parse created org key: err=%v body=%s", err, string(keyResponseBody))
	}
	orgAPIKey := createdKey.Key

	// Before pushing org config, a BYOK org key must not fall back to the platform Deepgram provider.
	blockedRequest := buildOrgMultipartAudioRequest(t, orgAPIKey, "/v1/audio/transcriptions", "deepgram/nova-3", "sample.mp3", []byte("ID3-mp3"))
	blockedRecorder := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(blockedRecorder, blockedRequest)
	if blockedRecorder.Code != http.StatusForbidden {
		t.Fatalf("pre-push status = %d, want %d: %s", blockedRecorder.Code, http.StatusForbidden, blockedRecorder.Body.String())
	}
	if len(snapshotCalls()) != 0 {
		t.Fatalf("upstream received %d call(s) before org config push, want 0", len(snapshotCalls()))
	}

	pushOrgDeepgram := func(apiKey string) {
		t.Helper()
		payload := map[string]any{
			"providers": map[string]any{
				deepgramProviderID: map[string]any{
					"api_key":        apiKey,
					"api_format":     deepgramProviderID,
					"models":         []string{"nova-3", "aura-2"},
					"enabled":        true,
					"timeout":        60,
					"max_concurrent": 100,
					"conn_pool_size": 100,
				},
			},
		}
		encoded, err := json.Marshal(payload)
		if err != nil {
			t.Fatalf("marshaling org config payload: %v", err)
		}
		adminJSONRequest(t, srv, adminToken, http.MethodPut, "/-/orgs/"+orgID+"/config", string(encoded), http.StatusOK)
	}

	pushOrgDeepgram(orgKeyFirst)

	storedConfigBytes := adminJSONRequest(t, srv, adminToken, http.MethodGet, "/-/orgs/"+orgID+"/config", "", http.StatusOK)
	if strings.Contains(string(storedConfigBytes), orgKeyFirst) {
		t.Fatalf("GET /-/orgs/%s/config leaked raw api_key", orgID)
	}

	transcriptionRequest := buildOrgMultipartAudioRequest(t, orgAPIKey, "/v1/audio/transcriptions", "deepgram/nova-3", "sample.mp3", []byte("ID3-non-wav-mp3"))
	transcriptionRecorder := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(transcriptionRecorder, transcriptionRequest)
	if transcriptionRecorder.Code != http.StatusOK {
		t.Fatalf("transcription status = %d, want 200: %s", transcriptionRecorder.Code, transcriptionRecorder.Body.String())
	}
	var transcriptionResponse struct {
		Text string `json:"text"`
	}
	if err := json.Unmarshal(transcriptionRecorder.Body.Bytes(), &transcriptionResponse); err != nil {
		t.Fatalf("unmarshaling transcription response: %v", err)
	}
	if transcriptionResponse.Text != expectedText {
		t.Errorf("transcription text = %q, want %q", transcriptionResponse.Text, expectedText)
	}
	if gotCost := transcriptionRecorder.Header().Get("x-agentcc-cost"); gotCost != expectedCost {
		t.Errorf("x-agentcc-cost = %q, want %q", gotCost, expectedCost)
	}

	speechRequest := httptest.NewRequest(http.MethodPost, "/v1/audio/speech", strings.NewReader(`{"model":"deepgram/aura-2","voice":"thalia-en","input":"hello org"}`))
	speechRequest.Header.Set("Authorization", "Bearer "+orgAPIKey)
	speechRequest.Header.Set("Content-Type", "application/json")
	speechRecorder := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(speechRecorder, speechRequest)
	if speechRecorder.Code != http.StatusOK {
		t.Fatalf("speech status = %d, want 200: %s", speechRecorder.Code, speechRecorder.Body.String())
	}
	if gotContentType := speechRecorder.Header().Get("Content-Type"); gotContentType != contentTypeAudioMPEG {
		t.Errorf("speech Content-Type = %q, want %s", gotContentType, contentTypeAudioMPEG)
	}
	if !bytes.Equal(speechRecorder.Body.Bytes(), expectedMP3) {
		t.Errorf("speech body = %q, want %q", speechRecorder.Body.String(), string(expectedMP3))
	}

	streamRequest := httptest.NewRequest(http.MethodPost, "/v1/audio/speech/stream", strings.NewReader(`{"model":"deepgram/aura-2","voice":"thalia-en","input":"stream org","response_format":"wav"}`))
	streamRequest.Header.Set("Authorization", "Bearer "+orgAPIKey)
	streamRequest.Header.Set("Content-Type", "application/json")
	streamRecorder := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(streamRecorder, streamRequest)
	if streamRecorder.Code != http.StatusOK {
		t.Fatalf("speech stream status = %d, want 200: %s", streamRecorder.Code, streamRecorder.Body.String())
	}
	if gotContentType := streamRecorder.Header().Get("Content-Type"); !strings.Contains(gotContentType, contentTypeEventStream) {
		t.Fatalf("speech stream Content-Type = %q, want %s", gotContentType, contentTypeEventStream)
	}
	var decodedAudio bytes.Buffer
	var chunkContentType string
	var sawDoneChunk, sawDoneSentinel bool
	for _, line := range strings.Split(streamRecorder.Body.String(), "\n") {
		if !strings.HasPrefix(line, "data: ") {
			continue
		}
		payload := strings.TrimPrefix(line, "data: ")
		if payload == "[DONE]" {
			sawDoneSentinel = true
			continue
		}
		var chunk models.AudioStreamChunk
		if err := json.Unmarshal([]byte(payload), &chunk); err != nil {
			t.Fatalf("unmarshaling speech stream chunk %q: %v", payload, err)
		}
		if chunk.Done {
			sawDoneChunk = true
			continue
		}
		chunkContentType = chunk.ContentType
		rawBytes, err := base64.StdEncoding.DecodeString(chunk.Data)
		if err != nil {
			t.Fatalf("decoding base64 speech chunk: %v", err)
		}
		decodedAudio.Write(rawBytes)
	}
	if chunkContentType != contentTypeAudioWAV {
		t.Errorf("speech stream chunk content_type = %q, want %s", chunkContentType, contentTypeAudioWAV)
	}
	if !bytes.Equal(decodedAudio.Bytes(), expectedWAV) {
		t.Errorf("decoded stream audio = %q, want %q", decodedAudio.String(), string(expectedWAV))
	}
	if !sawDoneChunk || !sawDoneSentinel {
		t.Errorf("speech stream termination: done_chunk=%v done_sentinel=%v, want both true", sawDoneChunk, sawDoneSentinel)
	}

	callsBeforeTranslation := len(snapshotCalls())
	translationRequest := buildOrgMultipartAudioRequest(t, orgAPIKey, "/v1/audio/translations", "deepgram/nova-3", "sample.mp3", []byte("ID3-mp3"))
	translationRecorder := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(translationRecorder, translationRequest)
	if translationRecorder.Code != http.StatusNotImplemented {
		t.Fatalf("translation status = %d, want 501: %s", translationRecorder.Code, translationRecorder.Body.String())
	}
	var errorResponse models.ErrorResponse
	if err := json.Unmarshal(translationRecorder.Body.Bytes(), &errorResponse); err != nil {
		t.Fatalf("unmarshaling translation error: %v", err)
	}
	if errorResponse.Error.Code != expectedNotSupportedCode {
		t.Errorf("translation error code = %q, want %q", errorResponse.Error.Code, expectedNotSupportedCode)
	}
	if len(snapshotCalls()) != callsBeforeTranslation {
		t.Errorf("translation hit upstream unexpectedly")
	}

	pushOrgDeepgram(orgKeyRotated)
	rotatedRequest := buildOrgMultipartAudioRequest(t, orgAPIKey, "/v1/audio/transcriptions", "deepgram/nova-3", "sample.mp3", []byte("ID3-mp3"))
	rotatedRecorder := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(rotatedRecorder, rotatedRequest)
	if rotatedRecorder.Code != http.StatusOK {
		t.Fatalf("post-rotation transcription status = %d, want 200: %s", rotatedRecorder.Code, rotatedRecorder.Body.String())
	}

	recorded := snapshotCalls()
	if len(recorded) != 4 {
		t.Fatalf("upstream call count = %d, want 4: %+v", len(recorded), recorded)
	}
	for index, call := range recorded {
		if call.authHeader == "Token "+platformKey {
			t.Fatalf("call %d used platform key instead of org key", index)
		}
	}
	if recorded[0].path != "/v1/listen" || recorded[0].model != "nova-3" || recorded[0].smartFormat != "true" || recorded[0].authHeader != "Token "+orgKeyFirst {
		t.Errorf("call[0] = %+v, want /v1/listen model=nova-3 smart_format=true orgKeyFirst", recorded[0])
	}
	if recorded[1].path != "/v1/speak" || recorded[1].model != "aura-2-thalia-en" || recorded[1].encoding != "mp3" || recorded[1].authHeader != "Token "+orgKeyFirst {
		t.Errorf("call[1] = %+v, want /v1/speak model=aura-2-thalia-en encoding=mp3 orgKeyFirst", recorded[1])
	}
	if recorded[2].path != "/v1/speak" || recorded[2].model != "aura-2-thalia-en" || recorded[2].encoding != "linear16" || recorded[2].container != "wav" || recorded[2].authHeader != "Token "+orgKeyFirst {
		t.Errorf("call[2] = %+v, want /v1/speak model=aura-2-thalia-en encoding=linear16 container=wav orgKeyFirst", recorded[2])
	}
	if recorded[3].path != "/v1/listen" || recorded[3].authHeader != "Token "+orgKeyRotated {
		t.Errorf("call[3] = %+v, want /v1/listen with rotated org key", recorded[3])
	}
}

func TestDeepgramManagedModeOrgConfigPushAndSSRFGuard(t *testing.T) {
	const (
		adminToken = "test-deepgram-managed-admin"
		orgID      = "org-deepgram-managed"
	)
	srv := newDeepgramOrgE2EServer(t, adminToken, map[string]config.ProviderConfig{})

	validPayload := `{"providers":{"` + deepgramProviderID + `":{"api_key":"managed-org-deepgram-key","base_url":"https://203.0.113.7","api_format":"` + deepgramProviderID + `","models":["nova-3","aura-2"],"enabled":true,"timeout":60,"max_concurrent":100,"conn_pool_size":100}}}`
	adminJSONRequest(t, srv, adminToken, http.MethodPut, "/-/orgs/"+orgID+"/config", validPayload, http.StatusOK)

	orgCfg := srv.handlers.tenantStore.Get(orgID)
	if orgCfg == nil || orgCfg.Providers[deepgramProviderID] == nil {
		t.Fatalf("pushed deepgram provider missing from tenant store")
	}
	deepgramCfg := orgCfg.Providers[deepgramProviderID]
	provider, err := srv.OrgProviderCache.GetOrCreateWithTenantConfig(orgID, deepgramProviderID, deepgramCfg.APIKey, deepgramCfg)
	if err != nil {
		t.Fatalf("GetOrCreateWithTenantConfig() error = %v", err)
	}
	if _, ok := provider.(providers.TranscriptionProvider); !ok {
		t.Errorf("managed-mode deepgram provider does not implement TranscriptionProvider")
	}
	if _, ok := provider.(providers.SpeechProvider); !ok {
		t.Errorf("managed-mode deepgram provider does not implement SpeechProvider")
	}
	if _, ok := provider.(providers.SpeechRelayProvider); !ok {
		t.Errorf("managed-mode deepgram provider does not implement SpeechRelayProvider")
	}
	if _, ok := provider.(providers.TranslationProvider); ok {
		t.Errorf("managed-mode deepgram provider unexpectedly implements TranslationProvider")
	}

	loopbackPayload := `{"providers":{"` + deepgramProviderID + `":{"api_key":"managed-org-deepgram-key","base_url":"http://127.0.0.1:1","api_format":"` + deepgramProviderID + `","models":["nova-3"],"enabled":true}}}`
	adminJSONRequest(t, srv, adminToken, http.MethodPut, "/-/orgs/"+orgID+"/config", loopbackPayload, http.StatusOK)

	loopbackCfg := srv.handlers.tenantStore.Get(orgID).Providers[deepgramProviderID]
	_, err = srv.OrgProviderCache.GetOrCreateWithTenantConfig(orgID, deepgramProviderID, loopbackCfg.APIKey, loopbackCfg)
	var baseURLErr *providers.BaseURLError
	if !errors.As(err, &baseURLErr) || baseURLErr.Reason != providers.BaseURLLoopback {
		t.Fatalf("loopback base_url error = %v, want *providers.BaseURLError with BaseURLLoopback", err)
	}
}
