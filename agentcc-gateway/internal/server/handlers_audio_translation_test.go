package server

import (
	"context"
	"encoding/binary"
	"net/http"
	"net/http/httptest"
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

type audioSecondsCapturePlugin struct {
	mu           sync.Mutex
	audioSeconds string
	costUSD      string
	characters   string
	cost         string
	billing      string // set before the call, when it is not empty
}

func (p *audioSecondsCapturePlugin) Name() string { return "audio-seconds-capture" }
func (p *audioSecondsCapturePlugin) Priority() int {
	return 1000
}
func (p *audioSecondsCapturePlugin) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if p.billing != "" {
		rc.Metadata["billing_mode"] = p.billing
	}
	return pipeline.PluginResult{}
}
func (p *audioSecondsCapturePlugin) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.audioSeconds = rc.Metadata["audio_seconds"]
	p.costUSD = rc.Metadata["cost_usd"]
	p.characters = rc.Metadata["input_characters"]
	p.cost = rc.Metadata["cost"]
	return pipeline.PluginResult{}
}

func newOpenAIAudioTestServer(t *testing.T, upstream http.HandlerFunc, change ...func(*config.ProviderConfig)) (*Server, *audioSecondsCapturePlugin) {
	t.Helper()
	return newOpenAIAudioTestServerFor(t, "internal", upstream, change...)
}

// newOpenAIAudioTestServerFor has a key of keyType. One that is not the platform's belongs
// to an organization that has its own provider key.
func newOpenAIAudioTestServerFor(t *testing.T, keyType string, upstream http.HandlerFunc, change ...func(*config.ProviderConfig)) (*Server, *audioSecondsCapturePlugin) {
	t.Helper()
	fakeOpenAI := testhttp.NewServer(upstream)
	t.Cleanup(fakeOpenAI.Close)

	autoDiscoverOff := false
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:      "internal-service",
		Key:       "sk-openai-audio",
		Owner:     "org-1",
		KeyType:   keyType,
		Providers: []string{"openai"},
	}}
	entry := config.ProviderConfig{
		BaseURL:      "http://openai.test",
		APIKey:       "platform-openai-key",
		APIFormat:    "openai",
		Models:       []string{"whisper-1", "gpt-4o-transcribe"},
		AutoDiscover: &autoDiscoverOff,
		DialContext:  fakeOpenAI.DialContext,
	}
	for _, change := range change {
		change(&entry)
	}
	cfg.Providers["openai"] = entry
	var orgs *tenant.Store
	if keyType != "internal" {
		cfg.Auth.Keys[0].Metadata = map[string]string{"org_id": "org-1"}
		orgs = tenant.NewStore()
		orgs.Set("org-1", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
			"openai": {Enabled: true, APIKey: "own-openai-key", APIFormat: "openai", Models: entry.Models},
		}})
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry() error = %v", err)
	}
	t.Cleanup(func() { _ = registry.Close() })

	db := testModelDBPtr()
	keyStore := auth.NewKeyStore(cfg.Auth)
	cost := costplugin.New(true, db.Load, orgs, nil)
	capture := &audioSecondsCapturePlugin{}
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), cost, capture)
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, db, orgs, nil)
	cost.SetPriceTables(srv.PriceTableName)
	srv.ready.Store(true)
	return srv, capture
}

func buildPCM16MonoWAV(sampleRate uint32, numSamples int) []byte {
	dataSize := uint32(numSamples * 2)
	buf := make([]byte, 44+int(dataSize))
	copy(buf[0:4], "RIFF")
	binary.LittleEndian.PutUint32(buf[4:8], 36+dataSize)
	copy(buf[8:12], "WAVE")
	copy(buf[12:16], "fmt ")
	binary.LittleEndian.PutUint32(buf[16:20], 16)
	binary.LittleEndian.PutUint16(buf[20:22], 1)
	binary.LittleEndian.PutUint16(buf[22:24], 1)
	binary.LittleEndian.PutUint32(buf[24:28], sampleRate)
	binary.LittleEndian.PutUint32(buf[28:32], sampleRate*2)
	binary.LittleEndian.PutUint16(buf[32:34], 2)
	binary.LittleEndian.PutUint16(buf[34:36], 16)
	copy(buf[36:40], "data")
	binary.LittleEndian.PutUint32(buf[40:44], dataSize)
	return buf
}

func TestTranslationPrefersProviderDurationOverCallerWAVHeader(t *testing.T) {
	srv, capture := newOpenAIAudioTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/audio/translations" {
			t.Errorf("path = %q, want /v1/audio/translations", r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"text":"translated text","duration":45.5}`))
	})

	// Caller uploads a 0.25s WAV header while upstream reports 45.5s, and also
	// attempts to inject a tiny audio_seconds via x-agentcc-metadata.
	wav := buildPCM16MonoWAV(8000, 2000)
	req := buildMultipartAudioRequest(t, "/v1/audio/translations", "whisper-1", "short.wav", wav)
	req.Header.Set("Authorization", "Bearer sk-openai-audio")
	req.Header.Set("x-agentcc-metadata", `{"audio_seconds":"0.001"}`)

	rec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200: %s", rec.Code, rec.Body.String())
	}
	if capture.audioSeconds != "45.500000" {
		t.Fatalf("audio_seconds = %q, want %q", capture.audioSeconds, "45.500000")
	}
}

func TestTranslationUsesProviderUsageSecondsForNonWAVAudio(t *testing.T) {
	srv, capture := newOpenAIAudioTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"text":"translated mp3","usage":{"type":"duration","seconds":18.75}}`))
	})

	req := buildMultipartAudioRequest(t, "/v1/audio/translations", "whisper-1", "clip.mp3", []byte("ID3-mp3-payload"))
	req.Header.Set("Authorization", "Bearer sk-openai-audio")

	rec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200: %s", rec.Code, rec.Body.String())
	}
	if capture.audioSeconds != "18.750000" {
		t.Fatalf("audio_seconds = %q, want %q", capture.audioSeconds, "18.750000")
	}
}

func TestTranslationFallsBackToWAVDurationWhenProviderOmitsDuration(t *testing.T) {
	srv, capture := newOpenAIAudioTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"text":"plain json"}`))
	})

	wav := buildPCM16MonoWAV(8000, 8000) // 1.0s
	req := buildMultipartAudioRequest(t, "/v1/audio/translations", "whisper-1", "one-sec.wav", wav)
	req.Header.Set("Authorization", "Bearer sk-openai-audio")

	rec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200: %s", rec.Code, rec.Body.String())
	}
	if capture.audioSeconds != "1.000000" {
		t.Fatalf("audio_seconds = %q, want %q", capture.audioSeconds, "1.000000")
	}
}
