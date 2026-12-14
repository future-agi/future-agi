package speech

import (
	"context"
	"errors"
	"net"
	"net/http"
	"net/url"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestEndpointKindAndRequestModel(t *testing.T) {
	cases := []struct {
		name      string
		vendor    string
		path      string
		rawQuery  string
		wantKind  Kind
		wantOK    bool
		wantModel string
	}{
		{
			name:      "deepgram listen with model",
			vendor:    "deepgram",
			path:      "/v1/listen",
			rawQuery:  "model=nova-3&encoding=linear16&sample_rate=16000",
			wantKind:  Transcription,
			wantOK:    true,
			wantModel: "deepgram/nova-3",
		},
		{
			name:      "deepgram listen without model",
			vendor:    "deepgram",
			path:      "/v1/listen",
			rawQuery:  "encoding=linear16&sample_rate=16000",
			wantKind:  Transcription,
			wantOK:    true,
			wantModel: "",
		},
		{
			name:      "deepgram speak splits aura voice",
			vendor:    "deepgram",
			path:      "/v1/speak",
			rawQuery:  "model=aura-2-thalia-en",
			wantKind:  Synthesis,
			wantOK:    true,
			wantModel: "deepgram/aura-2",
		},
		{
			name:      "deepgram speak keeps non-aura model",
			vendor:    "deepgram",
			path:      "/v1/speak",
			rawQuery:  "model=custom-tts-model",
			wantKind:  Synthesis,
			wantOK:    true,
			wantModel: "deepgram/custom-tts-model",
		},
		{
			name:      "cartesia tts model arrives in messages",
			vendor:    "cartesia",
			path:      "/tts/websocket",
			rawQuery:  "",
			wantKind:  Synthesis,
			wantOK:    true,
			wantModel: "",
		},
		{
			name:      "cartesia stt with model",
			vendor:    "cartesia",
			path:      "/stt/websocket",
			rawQuery:  "model=ink-whisper&encoding=pcm_s16le&sample_rate=16000",
			wantKind:  Transcription,
			wantOK:    true,
			wantModel: "cartesia/ink-whisper",
		},
		{
			name:      "cartesia stt turns with model",
			vendor:    "cartesia",
			path:      "/stt/turns/websocket",
			rawQuery:  "model=ink-whisper&encoding=pcm_s16le&sample_rate=16000",
			wantKind:  Transcription,
			wantOK:    true,
			wantModel: "cartesia/ink-whisper",
		},
		{
			name:      "unknown endpoint",
			vendor:    "deepgram",
			path:      "/v1/unknown",
			rawQuery:  "model=nova-3",
			wantKind:  "",
			wantOK:    false,
			wantModel: "",
		},
		{
			name:      "unknown vendor",
			vendor:    "openai",
			path:      "/v1/listen",
			rawQuery:  "model=nova-3",
			wantKind:  "",
			wantOK:    false,
			wantModel: "",
		},
	}

	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			query, err := url.ParseQuery(testCase.rawQuery)
			if err != nil {
				t.Fatalf("ParseQuery(%q): %v", testCase.rawQuery, err)
			}
			gotKind, gotOK := EndpointKind(testCase.vendor, testCase.path)
			if gotKind != testCase.wantKind || gotOK != testCase.wantOK {
				t.Errorf("EndpointKind(%q, %q) = (%q, %v), want (%q, %v)",
					testCase.vendor, testCase.path, gotKind, gotOK, testCase.wantKind, testCase.wantOK)
			}
			if gotModel := RequestModel(testCase.vendor, testCase.path, query); gotModel != testCase.wantModel {
				t.Errorf("RequestModel(%q, %q, %q) = %q, want %q",
					testCase.vendor, testCase.path, testCase.rawQuery, gotModel, testCase.wantModel)
			}
		})
	}
}

func TestNewValidationErrors(t *testing.T) {
	cases := []struct {
		name    string
		cfg     config.ProviderConfig
		wantErr string
	}{
		{
			name:    "unknown vendor format",
			cfg:     config.ProviderConfig{APIFormat: "unknown", APIKey: "secret"},
			wantErr: "unknown vendor",
		},
		{
			name:    "empty api key",
			cfg:     config.ProviderConfig{APIFormat: "deepgram"},
			wantErr: "api_key is required",
		},
		{
			name:    "base url with userinfo rejected",
			cfg:     config.ProviderConfig{APIFormat: "deepgram", APIKey: "secret", BaseURL: "https://user:pass@api.deepgram.com"},
			wantErr: "userinfo",
		},
		{
			name:    "base url with unsupported scheme rejected",
			cfg:     config.ProviderConfig{APIFormat: "deepgram", APIKey: "secret", BaseURL: "ftp://api.deepgram.com"},
			wantErr: "unsupported base_url scheme",
		},
		{
			name:    "base url missing host rejected",
			cfg:     config.ProviderConfig{APIFormat: "deepgram", APIKey: "secret", BaseURL: "https:///v1"},
			wantErr: "must include a host",
		},
	}

	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			_, err := New("speech-test", testCase.cfg)
			if err == nil {
				t.Fatalf("New() error = nil, want error containing %q", testCase.wantErr)
			}
			if !strings.Contains(err.Error(), testCase.wantErr) {
				t.Errorf("New() error = %q, want substring %q", err.Error(), testCase.wantErr)
			}
		})
	}
}

func TestNewBaseURLNormalizationAndWebSocketURL(t *testing.T) {
	cases := []struct {
		name        string
		vendor      string
		baseURL     string
		path        string
		query       url.Values
		wantBaseURL string
		wantWSURL   string
	}{
		{
			name:        "deepgram default",
			vendor:      "deepgram",
			baseURL:     "",
			path:        "/v1/speak",
			query:       url.Values{"model": {"aura-2-thalia-en"}},
			wantBaseURL: "https://api.deepgram.com",
			wantWSURL:   "wss://api.deepgram.com/v1/speak?model=aura-2-thalia-en",
		},
		{
			name:        "cartesia default",
			vendor:      "cartesia",
			baseURL:     "",
			path:        "/tts/websocket",
			wantBaseURL: "https://api.cartesia.ai",
			wantWSURL:   "wss://api.cartesia.ai/tts/websocket",
		},
		{
			name:        "uppercase https scheme with trailing slash and stripped query fragment",
			vendor:      "deepgram",
			baseURL:     "HTTPS://api.deepgram.com///?leaked=1#frag",
			path:        "/v1/speak",
			query:       url.Values{"model": {"aura-2-thalia-en"}},
			wantBaseURL: "https://api.deepgram.com",
			wantWSURL:   "wss://api.deepgram.com/v1/speak?model=aura-2-thalia-en",
		},
		{
			name:        "http scheme maps to ws and preserves path prefix",
			vendor:      "deepgram",
			baseURL:     "HTTP://127.0.0.1:9000/dg/",
			path:        "/v1/speak",
			wantBaseURL: "http://127.0.0.1:9000/dg",
			wantWSURL:   "ws://127.0.0.1:9000/dg/v1/speak",
		},
		{
			name:        "wss passthrough",
			vendor:      "cartesia",
			baseURL:     "WSS://api.cartesia.ai/",
			path:        "/tts/websocket",
			wantBaseURL: "wss://api.cartesia.ai",
			wantWSURL:   "wss://api.cartesia.ai/tts/websocket",
		},
		{
			name:        "ws passthrough",
			vendor:      "cartesia",
			baseURL:     "ws://127.0.0.1:9001",
			path:        "/tts/websocket",
			wantBaseURL: "ws://127.0.0.1:9001",
			wantWSURL:   "ws://127.0.0.1:9001/tts/websocket",
		},
	}

	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			provider, err := New(testCase.vendor+"-test", config.ProviderConfig{
				APIFormat: testCase.vendor,
				APIKey:    "vendor-secret",
				BaseURL:   testCase.baseURL,
			})
			if err != nil {
				t.Fatalf("New(): %v", err)
			}
			if provider.BaseURL() != testCase.wantBaseURL {
				t.Errorf("BaseURL() = %q, want %q", provider.BaseURL(), testCase.wantBaseURL)
			}
			session, err := provider.Open(testCase.path, testCase.query, http.Header{})
			if err != nil {
				t.Fatalf("Open(): %v", err)
			}
			if session.URL != testCase.wantWSURL {
				t.Errorf("session.URL = %q, want %q", session.URL, testCase.wantWSURL)
			}
		})
	}
}

func TestOpenPropagatesDialerStripsClientCredentialsAndValidatesAudio(t *testing.T) {
	dialCalled := false
	customDial := func(_ context.Context, _, _ string) (net.Conn, error) {
		dialCalled = true
		return nil, net.ErrClosed
	}

	deepgramProvider, err := New("deepgram-org", config.ProviderConfig{
		APIFormat:   "deepgram",
		APIKey:      "org-deepgram-secret",
		DialContext: customDial,
	})
	if err != nil {
		t.Fatalf("New(deepgram): %v", err)
	}

	callerQuery := url.Values{
		"model":       {"nova-3"},
		"encoding":    {"linear16"},
		"sample_rate": {"16000"},
		"channels":    {"2"},
		"api_key":     {"client-gateway-key"},
	}
	clientHeaders := http.Header{
		"Authorization":    {"Token client-gateway-key"},
		"X-API-Key":        {"client-gateway-key"},
		"Cartesia-Version": {"2025-04-16"},
	}
	session, err := deepgramProvider.Open("/v1/listen", callerQuery, clientHeaders)
	if err != nil {
		t.Fatalf("Open(): %v", err)
	}
	if callerQuery.Get("api_key") != "client-gateway-key" {
		t.Errorf("Open() mutated caller query: api_key = %q", callerQuery.Get("api_key"))
	}
	if session.Header.Get("Authorization") != "Token org-deepgram-secret" {
		t.Errorf("Authorization = %q, want Token org-deepgram-secret", session.Header.Get("Authorization"))
	}
	if session.Header.Get("X-API-Key") != "" {
		t.Errorf("client X-API-Key leaked to Deepgram header: %q", session.Header.Get("X-API-Key"))
	}
	if session.Header.Get("Cartesia-Version") != "" {
		t.Errorf("Cartesia-Version leaked to Deepgram header: %q", session.Header.Get("Cartesia-Version"))
	}
	if strings.Contains(session.URL, "api_key=") {
		t.Errorf("client api_key leaked into upstream URL: %q", session.URL)
	}
	if session.DialContext == nil {
		t.Fatal("session.DialContext = nil, want provider dialer")
	}
	_, _ = session.DialContext(context.Background(), "tcp", "api.deepgram.com:443")
	if !dialCalled {
		t.Error("session.DialContext did not invoke configured dialer")
	}
	// Multi-channel metering: 2 bytes/sample * 16000 Hz * 2 channels = 64000 bytes/sec.
	if err := session.ClientMessage(true, make([]byte, 32000)); err != nil {
		t.Fatalf("ClientMessage(binary): %v", err)
	}
	if err := session.ClientMessage(false, []byte(`{"type":"KeepAlive"}`)); err != nil {
		t.Fatalf("ClientMessage(text): %v", err)
	}
	if got := session.AudioSeconds(); got != 0.5 {
		t.Errorf("AudioSeconds() = %v, want 0.5", got)
	}

	// Unknown endpoint returns 404 unknown_endpoint.
	_, err = deepgramProvider.Open("/v1/unknown", url.Values{}, http.Header{})
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr.Status != http.StatusNotFound || apiErr.Code != "unknown_endpoint" {
		t.Fatalf("Open(unknown) = %v, want 404 unknown_endpoint", err)
	}

	// Unmeterable audio query returns 400 unmeterable_audio.
	for _, badQuery := range []url.Values{
		{},
		{"encoding": {"mp3"}, "sample_rate": {"16000"}},
		{"encoding": {"linear16"}, "sample_rate": {"0"}},
		{"encoding": {"linear16"}, "sample_rate": {"16000"}, "channels": {"0"}},
	} {
		_, err = deepgramProvider.Open("/v1/listen", badQuery, http.Header{})
		apiErr = nil
		if !errors.As(err, &apiErr) || apiErr.Status != http.StatusBadRequest || apiErr.Code != "unmeterable_audio" {
			t.Errorf("Open(%v) = %v, want 400 unmeterable_audio", badQuery, err)
		}
	}

	// Cartesia strips api_key without mutating caller query, forwards Cartesia-Version, and drops client Authorization.
	cartesiaProvider, err := New("cartesia-org", config.ProviderConfig{
		APIFormat: "cartesia",
		APIKey:    "org-cartesia-secret",
	})
	if err != nil {
		t.Fatalf("New(cartesia): %v", err)
	}
	cartesiaQuery := url.Values{"api_key": {"sk-client-gateway"}, "cartesia_version": {"2025-04-16"}}
	cartesiaSession, err := cartesiaProvider.Open("/tts/websocket", cartesiaQuery, http.Header{
		"Authorization":    {"Bearer sk-client-gateway"},
		"X-API-Key":        {"sk-client-gateway"},
		"Cartesia-Version": {"2025-04-16"},
	})
	if err != nil {
		t.Fatalf("Open(cartesia): %v", err)
	}
	if cartesiaQuery.Get("api_key") != "sk-client-gateway" {
		t.Errorf("Open(cartesia) mutated caller query: api_key = %q", cartesiaQuery.Get("api_key"))
	}
	if strings.Contains(cartesiaSession.URL, "api_key=") {
		t.Errorf("cartesia session URL leaked api_key: %q", cartesiaSession.URL)
	}
	if cartesiaSession.Header.Get("X-API-Key") != "org-cartesia-secret" {
		t.Errorf("X-API-Key = %q, want org-cartesia-secret", cartesiaSession.Header.Get("X-API-Key"))
	}
	if cartesiaSession.Header.Get("Authorization") != "" {
		t.Errorf("client Authorization leaked to Cartesia header: %q", cartesiaSession.Header.Get("Authorization"))
	}
	if cartesiaSession.Header.Get("Cartesia-Version") != "2025-04-16" {
		t.Errorf("Cartesia-Version = %q, want 2025-04-16", cartesiaSession.Header.Get("Cartesia-Version"))
	}
}

func TestSessionClientMessageMeteringAndAdmitModel(t *testing.T) {
	t.Run("deepgram synthesis meters Speak runes and extracts aura voice", func(t *testing.T) {
		provider, err := New("deepgram", config.ProviderConfig{APIFormat: "deepgram", APIKey: "dg-key"})
		if err != nil {
			t.Fatalf("New(): %v", err)
		}
		session, err := provider.Open("/v1/speak", url.Values{"model": {"aura-2-thalia-en"}}, http.Header{})
		if err != nil {
			t.Fatalf("Open(): %v", err)
		}
		if session.Model() != "deepgram/aura-2" {
			t.Errorf("Model() = %q, want deepgram/aura-2", session.Model())
		}
		if session.Voice() != "thalia-en" {
			t.Errorf("Voice() = %q, want thalia-en", session.Voice())
		}
		if session.AudioSeconds() != 0 {
			t.Errorf("AudioSeconds() on synthesis = %v, want 0", session.AudioSeconds())
		}
		if err := session.ClientMessage(true, []byte{1, 2, 3}); err != nil {
			t.Fatalf("ClientMessage(binary): %v", err)
		}
		if err := session.ClientMessage(false, []byte(`{"type":"Flush"}`)); err != nil {
			t.Fatalf("ClientMessage(Flush): %v", err)
		}
		if err := session.ClientMessage(false, []byte(`{"type":"Speak","text":"héllo"}`)); err != nil {
			t.Fatalf("ClientMessage(Speak): %v", err)
		}
		if session.Characters() != 5 {
			t.Errorf("Characters() = %d, want 5", session.Characters())
		}
	})

	t.Run("cartesia synthesis meters characters and rejects disallowed model without mutating state", func(t *testing.T) {
		provider, err := New("cartesia", config.ProviderConfig{APIFormat: "cartesia", APIKey: "ct-key"})
		if err != nil {
			t.Fatalf("New(): %v", err)
		}
		session, err := provider.Open("/tts/websocket", url.Values{}, http.Header{})
		if err != nil {
			t.Fatalf("Open(): %v", err)
		}
		if session.Model() != "" {
			t.Fatalf("initial Model() = %q, want empty", session.Model())
		}
		deniedErr := models.ErrForbidden("model disallowed")
		session.AdmitModel = func(model string) error {
			if model == "cartesia/sonic-3" {
				return deniedErr
			}
			return nil
		}

		// Invalid JSON is ignored without error.
		if err := session.ClientMessage(false, []byte(`not-json`)); err != nil {
			t.Fatalf("ClientMessage(invalid json) = %v, want nil", err)
		}

		// Disallowed first model leaves model, voice, and characters unchanged.
		err = session.ClientMessage(false, []byte(`{"model_id":"sonic-3","transcript":"blocked","voice":{"id":"v-blocked"}}`))
		if !errors.Is(err, deniedErr) {
			t.Fatalf("ClientMessage(disallowed first) = %v, want %v", err, deniedErr)
		}
		if session.Model() != "" || session.Voice() != "" || session.Characters() != 0 {
			t.Fatalf("disallowed frame mutated session: model=%q voice=%q chars=%d",
				session.Model(), session.Voice(), session.Characters())
		}

		// Allowed model updates model, voice, and characters.
		if err := session.ClientMessage(false, []byte(`{"model_id":"sonic-2","transcript":"héllo","voice":{"id":"v-ok"}}`)); err != nil {
			t.Fatalf("ClientMessage(allowed): %v", err)
		}
		if session.Model() != "cartesia/sonic-2" || session.Voice() != "v-ok" || session.Characters() != 5 {
			t.Fatalf("allowed frame state: model=%q voice=%q chars=%d",
				session.Model(), session.Voice(), session.Characters())
		}

		// Mid-session switch to disallowed model fails without mutating previous state.
		err = session.ClientMessage(false, []byte(`{"model_id":"sonic-3","transcript":"nope","voice":{"id":"v-bad"}}`))
		if !errors.Is(err, deniedErr) {
			t.Fatalf("ClientMessage(disallowed switch) = %v, want %v", err, deniedErr)
		}
		if session.Model() != "cartesia/sonic-2" || session.Voice() != "v-ok" || session.Characters() != 5 {
			t.Fatalf("disallowed switch mutated session: model=%q voice=%q chars=%d",
				session.Model(), session.Voice(), session.Characters())
		}
	})
}
