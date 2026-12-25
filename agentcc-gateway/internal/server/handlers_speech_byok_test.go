package server

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	rbacplugin "github.com/futureagi/agentcc-gateway/internal/plugins/rbac"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/speech"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type recordedSpeechDial struct {
	host            string
	path            string
	rawQuery        string
	authorization   string
	cartesiaKey     string
	cartesiaVersion string
}

func startRecordingSpeechUpstream(t *testing.T) (*httptest.Server, func() []recordedSpeechDial) {
	t.Helper()
	var mutex sync.Mutex
	var recorded []recordedSpeechDial
	upgrader := websocket.Upgrader{}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !websocket.IsWebSocketUpgrade(r) {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		mutex.Lock()
		recorded = append(recorded, recordedSpeechDial{
			host:            r.Host,
			path:            r.URL.Path,
			rawQuery:        r.URL.RawQuery,
			authorization:   r.Header.Get("Authorization"),
			cartesiaKey:     r.Header.Get("X-API-Key"),
			cartesiaVersion: r.Header.Get("Cartesia-Version"),
		})
		mutex.Unlock()
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		for {
			messageType, data, err := conn.ReadMessage()
			if err != nil {
				return
			}
			if err := conn.WriteMessage(messageType, data); err != nil {
				return
			}
		}
	}))
	t.Cleanup(upstream.Close)
	snapshot := func() []recordedSpeechDial {
		mutex.Lock()
		defer mutex.Unlock()
		copied := make([]recordedSpeechDial, len(recorded))
		copy(copied, recorded)
		return copied
	}
	return upstream, snapshot
}

func newSpeechBYOKGateway(
	t *testing.T,
	cfg *config.Config,
	tenantStore *tenant.Store,
	extraPlugins ...pipeline.Plugin,
) (*Server, *httptest.Server) {
	t.Helper()
	return newSpeechBYOKGatewayWithDeps(t, cfg, tenantStore, testModelDBPtr(), nil, nil, extraPlugins...)
}

func newSpeechBYOKGatewayWithDeps(
	t *testing.T,
	cfg *config.Config,
	tenantStore *tenant.Store,
	modelDB *atomic.Pointer[modeldb.ModelDB],
	grEngine *guardrails.Engine,
	policyStore *policy.Store,
	extraPlugins ...pipeline.Plugin,
) (*Server, *httptest.Server) {
	t.Helper()
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry(): %v", err)
	}
	t.Cleanup(func() { _ = registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	plugins := append([]pipeline.Plugin{authplugin.New(keyStore, true)}, extraPlugins...)
	engine := pipeline.NewEngine(plugins...)
	srv := New(cfg, "", registry, engine, keyStore, grEngine, policyStore, nil, modelDB, tenantStore, nil)
	t.Cleanup(srv.OrgProviderCache.EvictAll)
	srv.ready.Store(true)
	gateway := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(gateway.Close)
	return srv, gateway
}

func dialSpeechRelay(t *testing.T, gateway *httptest.Server, path string, headers http.Header) (*websocket.Conn, *http.Response, error) {
	t.Helper()
	wsURL := "ws" + strings.TrimPrefix(gateway.URL, "http") + path
	return websocket.DefaultDialer.Dial(wsURL, headers)
}

func readSpeechError(t *testing.T, resp *http.Response, wantStatus int) models.ErrorResponse {
	t.Helper()
	if resp == nil {
		t.Fatalf("response = nil, want HTTP %d", wantStatus)
	}
	body, err := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if err != nil {
		t.Fatalf("reading error response body: %v", err)
	}
	if resp.StatusCode != wantStatus {
		t.Fatalf("HTTP status = %d, want %d (body=%s)", resp.StatusCode, wantStatus, string(body))
	}
	var errResp models.ErrorResponse
	if unmarshalErr := json.Unmarshal(body, &errResp); unmarshalErr != nil {
		t.Fatalf("unmarshaling error response %q: %v", string(body), unmarshalErr)
	}
	return errResp
}

type speechPostSnapshot struct {
	provider        string
	model           string
	resolvedModel   string
	orgProvider     string
	servedBy        any
	audioSeconds    string
	inputCharacters string
	voice           string
	cost            string
	errorCount      int
	loggedError     string
	redactedError   string
}

type speechCapturePlugin struct {
	mu      sync.Mutex
	records []speechPostSnapshot
	done    chan speechPostSnapshot
}

func newSpeechCapturePlugin() *speechCapturePlugin {
	return &speechCapturePlugin{done: make(chan speechPostSnapshot, 16)}
}

func (p *speechCapturePlugin) Name() string  { return "speech-capture" }
func (p *speechCapturePlugin) Priority() int { return 900 }
func (p *speechCapturePlugin) ProcessRequest(_ context.Context, _ *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *speechCapturePlugin) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	snap := speechPostSnapshot{
		provider:        rc.Provider,
		model:           rc.Model,
		resolvedModel:   rc.ResolvedModel,
		orgProvider:     rc.Metadata["org_provider"],
		servedBy:        rc.ServedBy,
		audioSeconds:    rc.Metadata["audio_seconds"],
		inputCharacters: rc.Metadata["input_characters"],
		voice:           rc.Metadata["voice"],
		cost:            rc.Metadata["cost"],
		errorCount:      len(rc.Errors),
	}
	if len(rc.Errors) > 0 {
		lastErr := rc.Errors[len(rc.Errors)-1]
		snap.loggedError = rc.LoggedError(lastErr)
		var apiErr *models.APIError
		if errors.As(lastErr, &apiErr) {
			snap.redactedError = rc.RedactForLog(apiErr.Message)
		} else {
			snap.redactedError = rc.RedactForLog(lastErr.Error())
		}
	}
	p.mu.Lock()
	p.records = append(p.records, snap)
	p.mu.Unlock()
	p.done <- snap
	return pipeline.ResultContinue()
}

func (p *speechCapturePlugin) waitNext(t *testing.T) speechPostSnapshot {
	t.Helper()
	select {
	case snap := <-p.done:
		return snap
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for post-plugin snapshot")
		return speechPostSnapshot{}
	}
}

func TestSpeechRelayUsesOrgBYOKCredentialsAndPreservesPlatformPrecedence(t *testing.T) {
	upstream, getRecorded := startRecordingSpeechUpstream(t)
	autoDiscoverOff := false

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:     "org-byok-regular",
			Key:      "sk-org-byok",
			Owner:    "org-byok",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-byok"},
		},
		{
			Name:     "org-byok-with-marker",
			Key:      "sk-org-byok-marked",
			Owner:    "org-byok",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-byok", "auth_platform_speech": "true"},
		},
		{
			Name:     "org-no-byok-regular",
			Key:      "sk-org-plain",
			Owner:    "org-plain",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-plain"},
		},
		{
			Name:     "org-no-byok-harness",
			Key:      "sk-org-plain-harness",
			Owner:    "org-plain",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-plain", "auth_platform_speech": "true"},
		},
		{
			Name:     "internal-service",
			Key:      "sk-internal",
			Owner:    "org-byok",
			KeyType:  "internal",
			Metadata: map[string]string{"org_id": "org-byok"},
		},
	}
	// Exercise uppercase scheme + stripped base_url query/fragment on the live handler path.
	cfg.Providers["deepgram"] = config.ProviderConfig{
		BaseURL:      "HTTP://" + strings.TrimPrefix(upstream.URL, "http://") + "/?ignored=1#frag",
		APIKey:       "platform-deepgram-key",
		APIFormat:    "deepgram",
		AutoDiscover: &autoDiscoverOff,
	}
	cfg.Providers["cartesia"] = config.ProviderConfig{
		BaseURL:      upstream.URL,
		APIKey:       "platform-cartesia-key",
		APIFormat:    "cartesia",
		AutoDiscover: &autoDiscoverOff,
	}

	tenantStore := tenant.NewStore()
	tenantStore.Set("org-byok", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"deepgram": {APIKey: "org-deepgram-key", APIFormat: "deepgram", Enabled: true},
			"cartesia": {APIKey: "org-cartesia-key", APIFormat: "cartesia", Enabled: true},
		},
	})
	tenantStore.Set("org-plain", &tenant.OrgConfig{})

	_, gateway := newSpeechBYOKGateway(t, cfg, tenantStore)

	cases := []struct {
		name              string
		path              string
		authHeader        http.Header
		wantStatus        int
		wantErrCode       string
		wantErrSubstr     string
		wantPath          string
		wantUpstreamDG    string
		wantUpstreamCT    string
		wantCartesiaVer   string
		forbidQuerySubstr string
	}{
		{
			name:              "deepgram listen uses org BYOK key without platform marker",
			path:              "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			authHeader:        http.Header{"Authorization": {"Token sk-org-byok"}},
			wantStatus:        http.StatusSwitchingProtocols,
			wantPath:          "/v1/listen",
			wantUpstreamDG:    "Token org-deepgram-key",
			forbidQuerySubstr: "ignored=1",
		},
		{
			name:           "deepgram speak uses org BYOK key without platform marker",
			path:           "/deepgram/v1/speak?model=aura-2-thalia-en",
			authHeader:     http.Header{"Authorization": {"Token sk-org-byok"}},
			wantStatus:     http.StatusSwitchingProtocols,
			wantPath:       "/v1/speak",
			wantUpstreamDG: "Token org-deepgram-key",
		},
		{
			name:           "platform-marked key prefers platform credentials even when org has BYOK",
			path:           "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			authHeader:     http.Header{"Authorization": {"Token sk-org-byok-marked"}},
			wantStatus:     http.StatusSwitchingProtocols,
			wantPath:       "/v1/listen",
			wantUpstreamDG: "Token platform-deepgram-key",
		},
		{
			name:              "cartesia tts uses org BYOK key via api_key query param and strips it upstream",
			path:              "/cartesia/tts/websocket?api_key=sk-org-byok",
			authHeader:        http.Header{"Cartesia-Version": {"2025-04-16"}},
			wantStatus:        http.StatusSwitchingProtocols,
			wantPath:          "/tts/websocket",
			wantUpstreamCT:    "org-cartesia-key",
			wantCartesiaVer:   "2025-04-16",
			forbidQuerySubstr: "api_key=",
		},
		{
			name:           "cartesia stt uses org BYOK key",
			path:           "/cartesia/stt/websocket?model=ink-whisper&encoding=pcm_s16le&sample_rate=16000",
			authHeader:     http.Header{"X-API-Key": {"sk-org-byok"}},
			wantStatus:     http.StatusSwitchingProtocols,
			wantPath:       "/stt/websocket",
			wantUpstreamCT: "org-cartesia-key",
		},
		{
			name:           "cartesia stt turns uses org BYOK key",
			path:           "/cartesia/stt/turns/websocket?model=ink-whisper&encoding=pcm_s16le&sample_rate=16000",
			authHeader:     http.Header{"X-API-Key": {"sk-org-byok"}},
			wantStatus:     http.StatusSwitchingProtocols,
			wantPath:       "/stt/turns/websocket",
			wantUpstreamCT: "org-cartesia-key",
		},
		{
			name:           "internal key keeps platform deepgram credential",
			path:           "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			authHeader:     http.Header{"Authorization": {"Token sk-internal"}},
			wantStatus:     http.StatusSwitchingProtocols,
			wantPath:       "/v1/listen",
			wantUpstreamDG: "Token platform-deepgram-key",
		},
		{
			name:          "org without BYOK and without platform marker is refused",
			path:          "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			authHeader:    http.Header{"Authorization": {"Token sk-org-plain"}},
			wantStatus:    http.StatusForbidden,
			wantErrCode:   "permission_denied",
			wantErrSubstr: "platform's credentials",
		},
		{
			name:           "org without BYOK uses platform when key has platform marker",
			path:           "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			authHeader:     http.Header{"Authorization": {"Token sk-org-plain-harness"}},
			wantStatus:     http.StatusSwitchingProtocols,
			wantPath:       "/v1/listen",
			wantUpstreamDG: "Token platform-deepgram-key",
		},
	}

	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			beforeCount := len(getRecorded())
			conn, resp, err := dialSpeechRelay(t, gateway, testCase.path, testCase.authHeader)
			if conn != nil {
				defer conn.Close()
			}
			if testCase.wantStatus != http.StatusSwitchingProtocols {
				if err == nil {
					t.Fatalf("dial succeeded, want HTTP %d", testCase.wantStatus)
				}
				errResp := readSpeechError(t, resp, testCase.wantStatus)
				if testCase.wantErrCode != "" && errResp.Error.Code != testCase.wantErrCode {
					t.Errorf("error.code = %q, want %q (msg=%q)", errResp.Error.Code, testCase.wantErrCode, errResp.Error.Message)
				}
				if testCase.wantErrSubstr != "" && !strings.Contains(errResp.Error.Message, testCase.wantErrSubstr) {
					t.Errorf("error.message = %q, want substring %q", errResp.Error.Message, testCase.wantErrSubstr)
				}
				if len(getRecorded()) != beforeCount {
					t.Fatalf("refused request reached upstream")
				}
				return
			}
			if err != nil {
				status := 0
				if resp != nil {
					status = resp.StatusCode
					_ = resp.Body.Close()
				}
				t.Fatalf("dial = %v (HTTP %d), want 101", err, status)
			}
			payload := []byte(`{"type":"KeepAlive"}`)
			if err := conn.WriteMessage(websocket.TextMessage, payload); err != nil {
				t.Fatalf("WriteMessage(): %v", err)
			}
			_ = conn.SetReadDeadline(time.Now().Add(3 * time.Second))
			_, echoed, err := conn.ReadMessage()
			if err != nil || string(echoed) != string(payload) {
				t.Fatalf("ReadMessage() = (%q, %v), want %q", echoed, err, payload)
			}
			recorded := getRecorded()
			if len(recorded) != beforeCount+1 {
				t.Fatalf("recorded upstream dials = %d, want %d", len(recorded), beforeCount+1)
			}
			lastDial := recorded[len(recorded)-1]
			if lastDial.path != testCase.wantPath {
				t.Errorf("upstream path = %q, want %q", lastDial.path, testCase.wantPath)
			}
			if testCase.wantUpstreamDG != "" {
				if lastDial.authorization != testCase.wantUpstreamDG {
					t.Errorf("upstream Authorization = %q, want %q", lastDial.authorization, testCase.wantUpstreamDG)
				}
				if lastDial.cartesiaKey != "" {
					t.Errorf("unexpected upstream X-API-Key = %q on Deepgram dial", lastDial.cartesiaKey)
				}
			}
			if testCase.wantUpstreamCT != "" {
				if lastDial.cartesiaKey != testCase.wantUpstreamCT {
					t.Errorf("upstream X-API-Key = %q, want %q", lastDial.cartesiaKey, testCase.wantUpstreamCT)
				}
				if lastDial.authorization != "" {
					t.Errorf("unexpected upstream Authorization = %q on Cartesia dial", lastDial.authorization)
				}
			}
			if testCase.wantCartesiaVer != "" && lastDial.cartesiaVersion != testCase.wantCartesiaVer {
				t.Errorf("upstream Cartesia-Version = %q, want %q", lastDial.cartesiaVersion, testCase.wantCartesiaVer)
			}
			if testCase.forbidQuerySubstr != "" && strings.Contains(lastDial.rawQuery, testCase.forbidQuerySubstr) {
				t.Errorf("upstream rawQuery %q contains forbidden %q", lastDial.rawQuery, testCase.forbidQuerySubstr)
			}
			if strings.Contains(lastDial.rawQuery, "sk-org-byok") || strings.Contains(lastDial.authorization, "sk-org-byok") || strings.Contains(lastDial.cartesiaKey, "sk-org-byok") {
				t.Errorf("client gateway key leaked to upstream: %+v", lastDial)
			}
		})
	}
}

func TestSpeechRelayOrgBYOKCustomProviderIDAllowlistAndFormatSelection(t *testing.T) {
	upstream, getRecorded := startRecordingSpeechUpstream(t)
	autoDiscoverOff := false

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:      "scoped-to-prod",
			Key:       "sk-prod-only",
			Owner:     "org-multi",
			KeyType:   "byok",
			Providers: []string{"deepgram-prod"},
			Metadata:  map[string]string{"org_id": "org-multi"},
		},
		{
			// Unmarked org key whose allowlist permits only the platform ID "deepgram",
			// while the org has only "deepgram-prod": must fail closed on deepgram-prod
			// rather than falling back to the platform provider or platform-credentials check.
			Name:      "scoped-to-platform-id",
			Key:       "sk-platform-id-only",
			Owner:     "org-custom-only",
			KeyType:   "byok",
			Providers: []string{"deepgram"},
			Metadata:  map[string]string{"org_id": "org-custom-only"},
		},
		{
			Name:      "marked-disallowed-platform",
			Key:       "sk-marked-openai-only",
			Owner:     "org-multi",
			KeyType:   "byok",
			Providers: []string{"openai"},
			Metadata:  map[string]string{"org_id": "org-multi", "auth_platform_speech": "true"},
		},
		{
			Name:      "internal-disallowed-platform",
			Key:       "sk-internal-openai-only",
			Owner:     "platform",
			KeyType:   "internal",
			Providers: []string{"openai"},
		},
		{
			Name:     "tiebreak-exact-vendor",
			Key:      "sk-tiebreak",
			Owner:    "org-tiebreak",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-tiebreak"},
		},
		{
			Name:     "empty-apikey-unservable",
			Key:      "sk-empty-key",
			Owner:    "org-empty-key",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-empty-key"},
		},
		{
			Name:     "non-speech-format-skipped",
			Key:      "sk-non-speech",
			Owner:    "org-non-speech",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-non-speech"},
		},
	}
	for _, providerID := range []string{"deepgram", "acme-deepgram", "deepgram-backup", "deepgram-prod"} {
		cfg.Providers[providerID] = config.ProviderConfig{
			BaseURL:      upstream.URL,
			APIKey:       "platform-" + providerID + "-key",
			APIFormat:    "deepgram",
			AutoDiscover: &autoDiscoverOff,
		}
	}
	cfg.Providers["my-voice"] = config.ProviderConfig{
		BaseURL:      upstream.URL,
		APIKey:       "platform-openai-key",
		APIFormat:    "openai",
		AutoDiscover: &autoDiscoverOff,
	}

	tenantStore := tenant.NewStore()
	tenantStore.Set("org-multi", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			// Omit APIFormat to exercise ConfiguredAPIFormat inheriting from config.yaml.
			"deepgram-backup": {APIKey: "org-dg-backup-key", Enabled: true},
			"deepgram-prod":   {APIKey: "org-dg-prod-key", Enabled: true},
		},
	})
	tenantStore.Set("org-custom-only", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"deepgram-prod": {APIKey: "org-custom-prod-key", Enabled: true},
		},
	})
	tenantStore.Set("org-tiebreak", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			// "acme-deepgram" sorts before "deepgram", but exact vendor ID "deepgram" must win.
			"acme-deepgram": {APIKey: "org-acme-dg-key", Enabled: true},
			"deepgram":      {APIKey: "org-exact-dg-key", Enabled: true},
		},
	})
	tenantStore.Set("org-empty-key", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"deepgram": {APIKey: "", APIFormat: "deepgram", Enabled: true},
		},
	})
	tenantStore.Set("org-non-speech", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			// Custom base_url + APIFormat: "openai" must not match Deepgram speech relay.
			"deepgram": {APIKey: "org-openai-key", BaseURL: "https://203.0.113.5", APIFormat: "openai", Enabled: true},
			// Layered onto non-speech config.yaml entry: ConfiguredAPIFormat resolves "openai" and skips it.
			"my-voice": {APIKey: "org-my-voice-key", APIFormat: "deepgram", Enabled: true},
		},
	})

	_, gateway := newSpeechBYOKGateway(t, cfg, tenantStore)

	// 1. Key restricted to deepgram-prod skips deepgram-backup (with omitted APIFormat).
	conn, resp, err := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
		http.Header{"Authorization": {"Token sk-prod-only"}})
	if err != nil {
		status := 0
		if resp != nil {
			status = resp.StatusCode
			_ = resp.Body.Close()
		}
		t.Fatalf("scoped key dial failed: %v (HTTP %d)", err, status)
	}
	_ = conn.Close()
	recorded := getRecorded()
	if len(recorded) != 1 || recorded[0].authorization != "Token org-dg-prod-key" {
		t.Fatalf("recorded = %+v, want single dial with Token org-dg-prod-key", recorded)
	}

	// 2. Unmarked key allowing "deepgram" in an org that only has "deepgram-prod" fails closed on deepgram-prod.
	blockedConn, blockedResp, blockedErr := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
		http.Header{"Authorization": {"Token sk-platform-id-only"}})
	if blockedConn != nil {
		_ = blockedConn.Close()
	}
	if blockedErr == nil {
		t.Fatal("expected 403 for disallowed custom org provider")
	}
	errResp := readSpeechError(t, blockedResp, http.StatusForbidden)
	if !strings.Contains(errResp.Error.Message, "API key does not have access to provider: deepgram-prod") {
		t.Errorf("403 message = %q, want provider denial for deepgram-prod", errResp.Error.Message)
	}
	if len(getRecorded()) != 1 {
		t.Fatalf("disallowed org key reached upstream: recorded=%+v", getRecorded())
	}

	// 3. Platform-marked key disallowed from "deepgram" fails closed on platform allowlist.
	markedConn, markedResp, markedErr := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
		http.Header{"Authorization": {"Token sk-marked-openai-only"}})
	if markedConn != nil {
		_ = markedConn.Close()
	}
	if markedErr == nil {
		t.Fatal("expected 403 for platform-marked key disallowed from deepgram")
	}
	markedErrResp := readSpeechError(t, markedResp, http.StatusForbidden)
	if !strings.Contains(markedErrResp.Error.Message, "API key does not have access to provider: deepgram") {
		t.Errorf("marked 403 message = %q, want provider denial for deepgram", markedErrResp.Error.Message)
	}

	// 4. Internal key disallowed from "deepgram" gets 403 BEFORE 400 unmeterable_audio (missing encoding/sample_rate).
	internalConn, internalResp, internalErr := dialSpeechRelay(t, gateway, "/deepgram/v1/listen",
		http.Header{"Authorization": {"Token sk-internal-openai-only"}})
	if internalConn != nil {
		_ = internalConn.Close()
	}
	if internalErr == nil {
		t.Fatal("expected 403 before 400 unmeterable_audio for disallowed internal key")
	}
	internalErrResp := readSpeechError(t, internalResp, http.StatusForbidden)
	if !strings.Contains(internalErrResp.Error.Message, "API key does not have access to provider: deepgram") {
		t.Errorf("internal 403 message = %q, want provider denial for deepgram", internalErrResp.Error.Message)
	}

	// 5. Exact vendor ID "deepgram" wins over alphabetically-earlier "acme-deepgram".
	tieConn, tieResp, tieErr := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
		http.Header{"Authorization": {"Token sk-tiebreak"}})
	if tieErr != nil {
		status := 0
		if tieResp != nil {
			status = tieResp.StatusCode
			_ = tieResp.Body.Close()
		}
		t.Fatalf("tiebreak dial failed: %v (HTTP %d)", tieErr, status)
	}
	_ = tieConn.Close()
	recorded = getRecorded()
	if len(recorded) != 2 || recorded[1].authorization != "Token org-exact-dg-key" {
		t.Fatalf("tiebreak recorded = %+v, want Token org-exact-dg-key", recorded)
	}

	// 6. Enabled org provider with empty APIKey is unservable -> refused with platform-credentials 403.
	emptyConn, emptyResp, emptyErr := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
		http.Header{"Authorization": {"Token sk-empty-key"}})
	if emptyConn != nil {
		_ = emptyConn.Close()
	}
	if emptyErr == nil {
		t.Fatal("expected 403 for org provider with empty APIKey")
	}
	emptyErrResp := readSpeechError(t, emptyResp, http.StatusForbidden)
	if !strings.Contains(emptyErrResp.Error.Message, "platform's credentials") {
		t.Errorf("empty APIKey 403 message = %q, want platform's credentials refusal", emptyErrResp.Error.Message)
	}

	// 7. Non-speech api_format ("openai") entries are skipped instead of dialed or 502'd.
	nonSpeechConn, nonSpeechResp, nonSpeechErr := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
		http.Header{"Authorization": {"Token sk-non-speech"}})
	if nonSpeechConn != nil {
		_ = nonSpeechConn.Close()
	}
	if nonSpeechErr == nil {
		t.Fatal("expected 403 when org has only non-speech providers")
	}
	nonSpeechErrResp := readSpeechError(t, nonSpeechResp, http.StatusForbidden)
	if !strings.Contains(nonSpeechErrResp.Error.Message, "platform's credentials") {
		t.Errorf("non-speech 403 message = %q, want platform's credentials refusal", nonSpeechErrResp.Error.Message)
	}
	if len(getRecorded()) != 2 {
		t.Fatalf("unexpected extra upstream dials: %+v", getRecorded())
	}
}

func TestSpeechRelayOrgBYOKDisabledProviderFollowsPlatformPolicy(t *testing.T) {
	upstream, getRecorded := startRecordingSpeechUpstream(t)
	autoDiscoverOff := false

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:     "org-regular",
			Key:      "sk-disabled-regular",
			Owner:    "org-disabled",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-disabled"},
		},
		{
			Name:     "org-harness",
			Key:      "sk-disabled-harness",
			Owner:    "org-disabled",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-disabled", "auth_platform_speech": "true"},
		},
	}
	cfg.Providers["deepgram"] = config.ProviderConfig{
		BaseURL:      upstream.URL,
		APIKey:       "platform-deepgram-key",
		APIFormat:    "deepgram",
		AutoDiscover: &autoDiscoverOff,
	}

	tenantStore := tenant.NewStore()
	tenantStore.Set("org-disabled", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"deepgram": {APIKey: "org-disabled-key", APIFormat: "deepgram", Enabled: false},
		},
	})

	_, gateway := newSpeechBYOKGateway(t, cfg, tenantStore)

	conn, resp, err := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
		http.Header{"Authorization": {"Token sk-disabled-regular"}})
	if conn != nil {
		_ = conn.Close()
	}
	if err == nil {
		t.Fatal("disabled org provider with regular key unexpectedly succeeded")
	}
	errResp := readSpeechError(t, resp, http.StatusForbidden)
	if !strings.Contains(errResp.Error.Message, "platform's credentials") {
		t.Errorf("403 message = %q, want platform's credentials refusal", errResp.Error.Message)
	}
	if len(getRecorded()) != 0 {
		t.Fatalf("refused disabled org provider reached upstream: %+v", getRecorded())
	}

	harnessConn, harnessResp, harnessErr := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
		http.Header{"Authorization": {"Token sk-disabled-harness"}})
	if harnessErr != nil {
		status := 0
		if harnessResp != nil {
			status = harnessResp.StatusCode
			_ = harnessResp.Body.Close()
		}
		t.Fatalf("disabled org provider with platform-marked key = %v (HTTP %d), want 101", harnessErr, status)
	}
	_ = harnessConn.Close()
	recorded := getRecorded()
	if len(recorded) != 1 || recorded[0].authorization != "Token platform-deepgram-key" {
		t.Fatalf("recorded = %+v, want platform credential for marked key", recorded)
	}
}

func TestSpeechRelayOrgBYOKBaseURLErrorsFailClosed(t *testing.T) {
	platformUpstream, getPlatformRecorded := startRecordingSpeechUpstream(t)
	autoDiscoverOff := false

	cases := []struct {
		name           string
		vendor         string
		path           string
		baseURL        string
		wantStatus     int
		wantCode       string
		wantMsgPrefix  string
		forbidInMsg    string
		platformExists bool
		markedKey      bool
	}{
		{
			name:           "loopback blocked 403",
			vendor:         "deepgram",
			path:           "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			baseURL:        "http://127.0.0.1:1",
			wantStatus:     http.StatusForbidden,
			wantCode:       "provider_base_url_blocked",
			wantMsgPrefix:  `model "deepgram/nova-3" is served by your organization's provider "deepgram"`,
			forbidInMsg:    "127.0.0.1",
			platformExists: true,
		},
		{
			name:           "cloud metadata blocked 403",
			vendor:         "deepgram",
			path:           "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			baseURL:        "http://169.254.169.254",
			wantStatus:     http.StatusForbidden,
			wantCode:       "provider_base_url_blocked",
			forbidInMsg:    "169.254.169.254",
			platformExists: true,
		},
		{
			name:           "private RFC1918 blocked 403 without echoing IP",
			vendor:         "deepgram",
			path:           "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			baseURL:        "http://10.255.255.1",
			wantStatus:     http.StatusForbidden,
			wantCode:       "provider_base_url_blocked",
			forbidInMsg:    "10.255.255.1",
			platformExists: true,
		},
		{
			name:           "cartesia empty model uses clean speech relay message",
			vendor:         "cartesia",
			path:           "/cartesia/tts/websocket",
			baseURL:        "http://127.0.0.1:1",
			wantStatus:     http.StatusForbidden,
			wantCode:       "provider_base_url_blocked",
			wantMsgPrefix:  `cartesia speech relay is served by your organization's provider "cartesia"`,
			forbidInMsg:    `model "cartesia"`,
			platformExists: true,
		},
		{
			name:           "unresolvable host returns 502 provider_base_url_unusable",
			vendor:         "deepgram",
			path:           "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			baseURL:        "http://no-such-host.invalid",
			wantStatus:     http.StatusBadGateway,
			wantCode:       "provider_base_url_unusable",
			platformExists: true,
		},
		{
			name:           "invalid scheme returns 502 provider_base_url_unusable",
			vendor:         "deepgram",
			path:           "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			baseURL:        "ftp://files.example.com",
			wantStatus:     http.StatusBadGateway,
			wantCode:       "provider_base_url_unusable",
			platformExists: true,
		},
		{
			name:           "platform-marked key in managed mode still fails closed on SSRF org URL",
			vendor:         "deepgram",
			path:           "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			baseURL:        "http://10.255.255.1",
			wantStatus:     http.StatusForbidden,
			wantCode:       "provider_base_url_blocked",
			forbidInMsg:    "10.255.255.1",
			platformExists: false,
			markedKey:      true,
		},
	}

	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			keyMeta := map[string]string{"org_id": "org-ssrf"}
			if testCase.markedKey {
				keyMeta["auth_platform_speech"] = "true"
			}
			cfg.Auth.Keys = []config.AuthKeyConfig{{
				Name:     "org-ssrf",
				Key:      "sk-org-ssrf",
				Owner:    "org-ssrf",
				KeyType:  "byok",
				Metadata: keyMeta,
			}}
			if testCase.platformExists {
				cfg.Providers[testCase.vendor] = config.ProviderConfig{
					BaseURL:      platformUpstream.URL,
					APIKey:       "platform-" + testCase.vendor + "-key",
					APIFormat:    testCase.vendor,
					AutoDiscover: &autoDiscoverOff,
				}
			}

			tenantStore := tenant.NewStore()
			tenantStore.Set("org-ssrf", &tenant.OrgConfig{
				Providers: map[string]*tenant.ProviderConfig{
					testCase.vendor: {
						APIKey:    "org-vendor-key",
						BaseURL:   testCase.baseURL,
						APIFormat: testCase.vendor,
						Enabled:   true,
					},
				},
			})

			_, gateway := newSpeechBYOKGateway(t, cfg, tenantStore)

			beforeCount := len(getPlatformRecorded())
			header := http.Header{"Authorization": {"Token sk-org-ssrf"}}
			if testCase.vendor == "cartesia" {
				header = http.Header{"X-API-Key": {"sk-org-ssrf"}}
			}
			conn, resp, err := dialSpeechRelay(t, gateway, testCase.path, header)
			if conn != nil {
				_ = conn.Close()
			}
			if err == nil {
				t.Fatalf("expected HTTP %d for base_url %q", testCase.wantStatus, testCase.baseURL)
			}
			errResp := readSpeechError(t, resp, testCase.wantStatus)
			if errResp.Error.Code != testCase.wantCode {
				t.Errorf("error.code = %q, want %q (msg=%q)", errResp.Error.Code, testCase.wantCode, errResp.Error.Message)
			}
			if testCase.wantMsgPrefix != "" && !strings.HasPrefix(errResp.Error.Message, testCase.wantMsgPrefix) {
				t.Errorf("error.message = %q, want prefix %q", errResp.Error.Message, testCase.wantMsgPrefix)
			}
			if testCase.forbidInMsg != "" && strings.Contains(errResp.Error.Message, testCase.forbidInMsg) {
				t.Errorf("error.message %q must not contain %q", errResp.Error.Message, testCase.forbidInMsg)
			}
			if len(getPlatformRecorded()) != beforeCount {
				t.Fatalf("bad org base_url fell back to platform upstream")
			}
		})
	}
}

func TestSpeechDialerForEnforcesNetguardAndIgnoresEnvProxy(t *testing.T) {
	t.Run("nil DialContext returns default speechDialer", func(t *testing.T) {
		if got := speechDialerFor(&speech.Session{}); got != &speechDialer {
			t.Fatalf("speechDialerFor(nil DialContext) != &speechDialer")
		}
	})

	t.Run("live loopback websocket server is blocked by netguard", func(t *testing.T) {
		liveLoopback, getRecorded := startRecordingSpeechUpstream(t)
		session := &speech.Session{
			URL:         "ws" + strings.TrimPrefix(liveLoopback.URL, "http") + "/v1/listen",
			DialContext: netguard.DialContext(net.Dialer{Timeout: time.Second}, false),
		}
		dialer := speechDialerFor(session)
		conn, _, err := dialer.DialContext(context.Background(), session.URL, nil)
		if conn != nil {
			_ = conn.Close()
		}
		var blocked *netguard.BlockedError
		if !errors.As(err, &blocked) || blocked.Class != netguard.Loopback {
			t.Fatalf("dial live loopback = %v, want *netguard.BlockedError(Loopback)", err)
		}
		if len(getRecorded()) != 0 {
			t.Fatalf("netguard-blocked dial reached live loopback server")
		}
	})

	t.Run("non-loopback target ignores HTTP_PROXY and blocks via netguard", func(t *testing.T) {
		var proxyHit atomic.Bool
		proxyServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			proxyHit.Store(true)
			w.WriteHeader(http.StatusOK)
		}))
		defer proxyServer.Close()

		t.Setenv("HTTP_PROXY", proxyServer.URL)
		t.Setenv("http_proxy", proxyServer.URL)
		t.Setenv("HTTPS_PROXY", proxyServer.URL)
		t.Setenv("https_proxy", proxyServer.URL)

		session := &speech.Session{
			URL:         "ws://169.254.169.254/v1/listen",
			DialContext: netguard.DialContext(net.Dialer{Timeout: time.Second}, false),
		}
		dialer := speechDialerFor(session)
		if dialer.Proxy != nil {
			t.Fatal("speechDialerFor kept non-nil Proxy on guarded dialer")
		}
		if dialer.NetDialContext == nil {
			t.Fatal("speechDialerFor dropped NetDialContext on guarded dialer")
		}
		conn, _, err := dialer.DialContext(context.Background(), session.URL, nil)
		if conn != nil {
			_ = conn.Close()
		}
		var blocked *netguard.BlockedError
		if !errors.As(err, &blocked) || blocked.Class != netguard.Forbidden {
			t.Fatalf("dial metadata target = %v, want *netguard.BlockedError(Forbidden)", err)
		}
		if proxyHit.Load() {
			t.Fatal("speechDialerFor routed tenant-guarded WebSocket through HTTP_PROXY")
		}
	})
}

func TestSpeechRelayManagedModeEndToEndAndKeyRotation(t *testing.T) {
	const adminToken = "speech-byok-admin-token"

	var upstreamMu sync.Mutex
	var upstreamDials []recordedSpeechDial
	upgrader := websocket.Upgrader{}
	tlsUpstream := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		upstreamMu.Lock()
		upstreamDials = append(upstreamDials, recordedSpeechDial{
			host:            r.Host,
			path:            r.URL.Path,
			rawQuery:        r.URL.RawQuery,
			authorization:   r.Header.Get("Authorization"),
			cartesiaKey:     r.Header.Get("X-API-Key"),
			cartesiaVersion: r.Header.Get("Cartesia-Version"),
		})
		upstreamMu.Unlock()
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		for {
			messageType, data, err := conn.ReadMessage()
			if err != nil {
				return
			}
			if err := conn.WriteMessage(messageType, data); err != nil {
				return
			}
		}
	}))
	defer tlsUpstream.Close()

	savedDialer := speechDialer
	speechDialer = websocket.Dialer{
		HandshakeTimeout: speechDialTimeout,
		TLSClientConfig:  &tls.Config{InsecureSkipVerify: true},
		NetDialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			switch addr {
			case "api.deepgram.com:443", "api.cartesia.ai:443":
				var dialer net.Dialer
				return dialer.DialContext(ctx, network, tlsUpstream.Listener.Addr().String())
			default:
				return nil, net.UnknownNetworkError("unexpected dial addr: " + addr)
			}
		},
	}
	t.Cleanup(func() { speechDialer = savedDialer })

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Admin.Token = adminToken
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:     "org-managed-speech",
			Key:      "sk-managed-speech",
			Owner:    "org-managed",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-managed"},
		},
		{
			Name:     "org-managed-marked",
			Key:      "sk-managed-marked",
			Owner:    "org-managed",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-managed", "auth_platform_speech": "true"},
		},
	}
	// Deliberately configure ZERO platform providers in cfg.Providers.

	tenantStore := tenant.NewStore()
	srv, gateway := newSpeechBYOKGateway(t, cfg, tenantStore)

	// 1. Unauthenticated request returns 401 before provider resolution.
	unauthConn, unauthResp, unauthErr := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000", nil)
	if unauthConn != nil {
		_ = unauthConn.Close()
	}
	if unauthErr == nil {
		t.Fatal("expected 401 for unauthenticated managed-mode request")
	}
	_ = readSpeechError(t, unauthResp, http.StatusUnauthorized)

	// 2. Authenticated org key with zero platform & zero org providers returns 404 provider_not_configured.
	missingConn, missingResp, missingErr := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
		http.Header{"Authorization": {"Token sk-managed-speech"}})
	if missingConn != nil {
		_ = missingConn.Close()
	}
	if missingErr == nil {
		t.Fatal("expected 404 when neither platform nor org configures vendor")
	}
	missingErrResp := readSpeechError(t, missingResp, http.StatusNotFound)
	if missingErrResp.Error.Code != "provider_not_configured" {
		t.Errorf("404 code = %q, want provider_not_configured", missingErrResp.Error.Code)
	}

	// 3. Push Deepgram & Cartesia org BYOK configs via PUT with EMPTY base_url and OMITTED api_format.
	firstPayload := `{"providers":{` +
		`"deepgram":{"api_key":"managed-dg-v1","enabled":true},` +
		`"cartesia":{"api_key":"managed-ct-v1","enabled":true}` +
		`}}`
	adminJSONRequest(t, srv, adminToken, http.MethodPut, "/-/orgs/org-managed/config", firstPayload, http.StatusOK)

	dialAndEcho := func(path string, headers http.Header, message string) recordedSpeechDial {
		t.Helper()
		conn, resp, err := dialSpeechRelay(t, gateway, path, headers)
		if err != nil {
			status := 0
			if resp != nil {
				status = resp.StatusCode
				_ = resp.Body.Close()
			}
			t.Fatalf("dial(%s) = %v (HTTP %d), want 101", path, err, status)
		}
		defer conn.Close()
		if err := conn.WriteMessage(websocket.TextMessage, []byte(message)); err != nil {
			t.Fatalf("WriteMessage(): %v", err)
		}
		_ = conn.SetReadDeadline(time.Now().Add(3 * time.Second))
		_, echoed, err := conn.ReadMessage()
		if err != nil || string(echoed) != message {
			t.Fatalf("ReadMessage() = (%q, %v), want %q", echoed, err, message)
		}
		upstreamMu.Lock()
		defer upstreamMu.Unlock()
		return upstreamDials[len(upstreamDials)-1]
	}

	dgV1 := dialAndEcho("/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
		http.Header{"Authorization": {"Token sk-managed-speech"}}, `{"type":"KeepAlive"}`)
	if dgV1.host != "api.deepgram.com" || dgV1.path != "/v1/listen" || dgV1.authorization != "Token managed-dg-v1" {
		t.Fatalf("managed Deepgram v1 dial = %+v", dgV1)
	}

	ctV1 := dialAndEcho("/cartesia/tts/websocket",
		http.Header{"X-API-Key": {"sk-managed-speech"}, "Cartesia-Version": {"2025-04-16"}},
		`{"model_id":"sonic-3","transcript":"hi"}`)
	if ctV1.host != "api.cartesia.ai" || ctV1.path != "/tts/websocket" || ctV1.cartesiaKey != "managed-ct-v1" || ctV1.cartesiaVersion != "2025-04-16" {
		t.Fatalf("managed Cartesia v1 dial = %+v", ctV1)
	}

	// 4. Platform-marked key falls through to org BYOK when platform has no provider configured.
	markedDial := dialAndEcho("/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
		http.Header{"Authorization": {"Token sk-managed-marked"}}, `{"type":"KeepAlive"}`)
	if markedDial.host != "api.deepgram.com" || markedDial.authorization != "Token managed-dg-v1" {
		t.Fatalf("marked key managed-mode fallback dial = %+v, want Token managed-dg-v1", markedDial)
	}

	// 5. Rotate Deepgram key via PUT and verify live dial sends v2 credential.
	rotatedPayload := `{"providers":{` +
		`"deepgram":{"api_key":"managed-dg-v2","enabled":true},` +
		`"cartesia":{"api_key":"managed-ct-v1","enabled":true}` +
		`}}`
	adminJSONRequest(t, srv, adminToken, http.MethodPut, "/-/orgs/org-managed/config", rotatedPayload, http.StatusOK)

	dgV2 := dialAndEcho("/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
		http.Header{"Authorization": {"Token sk-managed-speech"}}, `{"type":"KeepAlive"}`)
	if dgV2.host != "api.deepgram.com" || dgV2.authorization != "Token managed-dg-v2" {
		t.Fatalf("rotated Deepgram v2 dial = %+v, want Token managed-dg-v2", dgV2)
	}
}

func TestSpeechRelayOrgBYOKEnforcesRBACBeforeBuildAndSelectsAllowedCandidate(t *testing.T) {
	upstream, getRecorded := startRecordingSpeechUpstream(t)
	autoDiscoverOff := false

	t.Run("denied role refuses before org build/SSRF check and before unmeterable_audio", func(t *testing.T) {
		cfg := config.DefaultConfig()
		cfg.Auth.Enabled = true
		cfg.Auth.Keys = []config.AuthKeyConfig{{
			Name:     "org-rbac-denied",
			Key:      "sk-org-rbac-denied",
			Owner:    "org-rbac",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-rbac", "role": "restricted"},
		}}
		cfg.Providers["deepgram"] = config.ProviderConfig{
			BaseURL:      upstream.URL,
			APIKey:       "platform-deepgram-key",
			APIFormat:    "deepgram",
			AutoDiscover: &autoDiscoverOff,
		}
		tenantStore := tenant.NewStore()
		tenantStore.Set("org-rbac", &tenant.OrgConfig{
			Providers: map[string]*tenant.ProviderConfig{
				// SSRF-blocked base_url: if GetOrCreate ran before RBAC, caller would see provider_base_url_blocked.
				"deepgram": {APIKey: "org-rbac-dg-key", BaseURL: "http://127.0.0.1:1", APIFormat: "deepgram", Enabled: true},
			},
		})

		rbac := rbacplugin.New(fallbackRoleStore("models:*", "providers:openai"), true)
		srv, gateway := newSpeechBYOKGateway(t, cfg, tenantStore, rbac)

		// Also omit encoding/sample_rate so relayer.Open would return 400 if reached before RBAC.
		conn, resp, err := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3",
			http.Header{"Authorization": {"Token sk-org-rbac-denied"}})
		if conn != nil {
			_ = conn.Close()
		}
		if err == nil {
			t.Fatal("expected RBAC 403 refusal")
		}
		errResp := readSpeechError(t, resp, http.StatusForbidden)
		if !strings.Contains(errResp.Error.Message, "RBAC:") || !strings.Contains(errResp.Error.Message, "deepgram") {
			t.Errorf("403 message = %q, want RBAC refusal for deepgram (not SSRF or 400)", errResp.Error.Message)
		}
		if srv.OrgProviderCache.Count() != 0 {
			t.Errorf("OrgProviderCache.Count() = %d, want 0 (unauthorized caller must not populate cache)", srv.OrgProviderCache.Count())
		}
		if len(getRecorded()) != 0 {
			t.Fatal("RBAC-denied request reached upstream")
		}
	})

	t.Run("multi-provider RBAC selects allowed secondary custom provider without building denied one", func(t *testing.T) {
		cfg := config.DefaultConfig()
		cfg.Auth.Enabled = true
		cfg.Auth.Keys = []config.AuthKeyConfig{{
			Name:     "org-rbac-multi",
			Key:      "sk-org-rbac-multi",
			Owner:    "org-rbac-multi",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-rbac-multi", "role": "restricted"},
		}}
		for _, providerID := range []string{"deepgram", "deepgram-backup", "deepgram-prod"} {
			cfg.Providers[providerID] = config.ProviderConfig{
				BaseURL:      upstream.URL,
				APIKey:       "platform-" + providerID + "-key",
				APIFormat:    "deepgram",
				AutoDiscover: &autoDiscoverOff,
			}
		}
		tenantStore := tenant.NewStore()
		tenantStore.Set("org-rbac-multi", &tenant.OrgConfig{
			Providers: map[string]*tenant.ProviderConfig{
				"deepgram-backup": {APIKey: "org-dg-backup-key", APIFormat: "deepgram", Enabled: true},
				"deepgram-prod":   {APIKey: "org-dg-prod-key", APIFormat: "deepgram", Enabled: true},
			},
		})

		rbac := rbacplugin.New(fallbackRoleStore("models:*", "providers:deepgram-prod"), true)
		srv, gateway := newSpeechBYOKGateway(t, cfg, tenantStore, rbac)

		beforeCount := len(getRecorded())
		conn, resp, err := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			http.Header{"Authorization": {"Token sk-org-rbac-multi"}})
		if err != nil {
			status := 0
			if resp != nil {
				status = resp.StatusCode
				_ = resp.Body.Close()
			}
			t.Fatalf("multi-provider RBAC dial = %v (HTTP %d), want 101", err, status)
		}
		_ = conn.Close()

		recorded := getRecorded()
		if len(recorded) != beforeCount+1 || recorded[len(recorded)-1].authorization != "Token org-dg-prod-key" {
			t.Fatalf("recorded = %+v, want Token org-dg-prod-key", recorded)
		}
		if srv.OrgProviderCache.Get("org-rbac-multi", "deepgram-backup") != nil {
			t.Error("denied candidate deepgram-backup should not have been built or cached")
		}
		if srv.OrgProviderCache.Get("org-rbac-multi", "deepgram-prod") == nil {
			t.Error("selected candidate deepgram-prod should be cached")
		}
	})
}

func TestSpeechRelayOrgBYOKCartesiaAdmitModelAndAccessGroups(t *testing.T) {
	autoDiscoverOff := false

	startCartesiaRecorder := func(t *testing.T) (*httptest.Server, func() ([]string, []string)) {
		t.Helper()
		var mu sync.Mutex
		var modelsSeen []string
		var keysSeen []string
		upgrader := websocket.Upgrader{}
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if !websocket.IsWebSocketUpgrade(r) {
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			mu.Lock()
			keysSeen = append(keysSeen, r.Header.Get("X-API-Key"))
			mu.Unlock()
			conn, err := upgrader.Upgrade(w, r, nil)
			if err != nil {
				return
			}
			defer conn.Close()
			for {
				_, data, err := conn.ReadMessage()
				if err != nil {
					return
				}
				var frame struct {
					ModelID string `json:"model_id"`
				}
				_ = json.Unmarshal(data, &frame)
				mu.Lock()
				modelsSeen = append(modelsSeen, frame.ModelID)
				mu.Unlock()
				if err := conn.WriteMessage(websocket.TextMessage, []byte(`{"type":"done"}`)); err != nil {
					return
				}
			}
		}))
		t.Cleanup(srv.Close)
		return srv, func() ([]string, []string) {
			mu.Lock()
			defer mu.Unlock()
			return append([]string(nil), modelsSeen...), append([]string(nil), keysSeen...)
		}
	}

	t.Run("BYOK Cartesia enforces key model list on first frame and mid-session switch", func(t *testing.T) {
		for _, testCase := range []struct {
			name      string
			requests  []string
			forwarded []string
		}{
			{name: "first frame disallowed", requests: []string{"sonic-3"}, forwarded: nil},
			{name: "mid-session switch disallowed", requests: []string{"sonic-2", "sonic-3", "sonic-2"}, forwarded: []string{"sonic-2"}},
		} {
			t.Run(testCase.name, func(t *testing.T) {
				upstream, getSeen := startCartesiaRecorder(t)
				cfg := config.DefaultConfig()
				cfg.Auth.Enabled = true
				cfg.Auth.Keys = []config.AuthKeyConfig{{
					Name:     "byok-cartesia-models",
					Key:      "sk-byok-ct-models",
					Owner:    "org-ct",
					KeyType:  "byok",
					Models:   []string{"cartesia/sonic-2"},
					Metadata: map[string]string{"org_id": "org-ct"},
				}}
				cfg.Providers["cartesia"] = config.ProviderConfig{
					BaseURL:      upstream.URL,
					APIKey:       "platform-cartesia-key",
					APIFormat:    "cartesia",
					AutoDiscover: &autoDiscoverOff,
				}
				tenantStore := tenant.NewStore()
				tenantStore.Set("org-ct", &tenant.OrgConfig{
					Providers: map[string]*tenant.ProviderConfig{
						"cartesia": {APIKey: "org-cartesia-secret", APIFormat: "cartesia", Enabled: true},
					},
				})
				_, gateway := newSpeechBYOKGateway(t, cfg, tenantStore)

				client, resp, err := dialSpeechRelay(t, gateway, "/cartesia/tts/websocket",
					http.Header{"X-API-Key": {"sk-byok-ct-models"}})
				if err != nil {
					status := 0
					if resp != nil {
						status = resp.StatusCode
						_ = resp.Body.Close()
					}
					t.Fatalf("dial failed: %v (HTTP %d)", err, status)
				}
				defer client.Close()

				var closeErr *websocket.CloseError
				for _, model := range testCase.requests {
					frame := `{"model_id":"` + model + `","transcript":"hello","voice":{"mode":"id","id":"v1"}}`
					if err := client.WriteMessage(websocket.TextMessage, []byte(frame)); err != nil {
						break
					}
					_ = client.SetReadDeadline(time.Now().Add(3 * time.Second))
					if _, _, err := client.ReadMessage(); err != nil {
						if !errors.As(err, &closeErr) {
							t.Fatalf("ReadMessage(%s): %v", model, err)
						}
						break
					}
				}
				if closeErr == nil || closeErr.Code != websocket.ClosePolicyViolation {
					t.Fatalf("closeErr = %v, want ClosePolicyViolation (1008)", closeErr)
				}
				if !strings.Contains(closeErr.Text, "cartesia/sonic-3") {
					t.Errorf("close text = %q, want cartesia/sonic-3", closeErr.Text)
				}
				modelsSeen, keysSeen := getSeen()
				if strings.Join(modelsSeen, ",") != strings.Join(testCase.forwarded, ",") {
					t.Errorf("upstream models = %v, want %v", modelsSeen, testCase.forwarded)
				}
				if len(keysSeen) != 1 || keysSeen[0] != "org-cartesia-secret" {
					t.Errorf("upstream keys = %v, want [org-cartesia-secret]", keysSeen)
				}
			})
		}
	})

	t.Run("BYOK Cartesia AdmitModel enforces RBAC model rules", func(t *testing.T) {
		upstream, getSeen := startCartesiaRecorder(t)
		cfg := config.DefaultConfig()
		cfg.Auth.Enabled = true
		cfg.Auth.Keys = []config.AuthKeyConfig{{
			Name:     "byok-cartesia-rbac",
			Key:      "sk-byok-ct-rbac",
			Owner:    "org-ct-rbac",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-ct-rbac", "role": "restricted"},
		}}
		cfg.Providers["cartesia"] = config.ProviderConfig{
			BaseURL:      upstream.URL,
			APIKey:       "platform-cartesia-key",
			APIFormat:    "cartesia",
			AutoDiscover: &autoDiscoverOff,
		}
		tenantStore := tenant.NewStore()
		tenantStore.Set("org-ct-rbac", &tenant.OrgConfig{
			Providers: map[string]*tenant.ProviderConfig{
				"cartesia": {APIKey: "org-cartesia-rbac-key", APIFormat: "cartesia", Enabled: true},
			},
		})
		rbac := rbacplugin.New(fallbackRoleStore("providers:cartesia", "models:cartesia/sonic-2"), true)
		_, gateway := newSpeechBYOKGateway(t, cfg, tenantStore, rbac)

		client, resp, err := dialSpeechRelay(t, gateway, "/cartesia/tts/websocket",
			http.Header{"X-API-Key": {"sk-byok-ct-rbac"}})
		if err != nil {
			status := 0
			if resp != nil {
				status = resp.StatusCode
				_ = resp.Body.Close()
			}
			t.Fatalf("dial failed: %v (HTTP %d)", err, status)
		}
		defer client.Close()

		// Allowed model passes through.
		if err := client.WriteMessage(websocket.TextMessage, []byte(`{"model_id":"sonic-2","transcript":"ok"}`)); err != nil {
			t.Fatalf("write sonic-2: %v", err)
		}
		_ = client.SetReadDeadline(time.Now().Add(3 * time.Second))
		if _, data, err := client.ReadMessage(); err != nil || string(data) != `{"type":"done"}` {
			t.Fatalf("sonic-2 reply = (%q, %v), want done", data, err)
		}

		// Disallowed model is blocked by engine.AdmitModel (RBAC).
		if err := client.WriteMessage(websocket.TextMessage, []byte(`{"model_id":"sonic-3","transcript":"blocked"}`)); err != nil {
			t.Fatalf("write sonic-3: %v", err)
		}
		_ = client.SetReadDeadline(time.Now().Add(3 * time.Second))
		_, _, err = client.ReadMessage()
		var closeErr *websocket.CloseError
		if !errors.As(err, &closeErr) || closeErr.Code != websocket.ClosePolicyViolation {
			t.Fatalf("RBAC model denial closeErr = %v, want 1008 ClosePolicyViolation", err)
		}
		if !strings.Contains(closeErr.Text, "RBAC:") || !strings.Contains(closeErr.Text, "cartesia/sonic-3") {
			t.Errorf("close text = %q, want RBAC refusal for cartesia/sonic-3", closeErr.Text)
		}
		modelsSeen, keysSeen := getSeen()
		if strings.Join(modelsSeen, ",") != "sonic-2" {
			t.Errorf("upstream models = %v, want [sonic-2]", modelsSeen)
		}
		if len(keysSeen) != 1 || keysSeen[0] != "org-cartesia-rbac-key" {
			t.Errorf("upstream keys = %v, want [org-cartesia-rbac-key]", keysSeen)
		}
	})

	t.Run("BYOK enforces key_access_groups on Deepgram handshake and Cartesia frames", func(t *testing.T) {
		dgUpstream, getDGRecorded := startRecordingSpeechUpstream(t)
		ctUpstream, getCTSeen := startCartesiaRecorder(t)

		cfg := config.DefaultConfig()
		cfg.Auth.Enabled = true
		cfg.Routing.AccessGroups = config.AccessGroupsConfig{
			"voice-limited": {Models: []string{"deepgram/aura-2", "cartesia/sonic-2"}},
		}
		cfg.Auth.Keys = []config.AuthKeyConfig{{
			Name:     "byok-access-group",
			Key:      "sk-byok-ag",
			Owner:    "org-ag",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-ag", "access_groups": "voice-limited"},
		}}
		cfg.Providers["deepgram"] = config.ProviderConfig{
			BaseURL:      dgUpstream.URL,
			APIKey:       "platform-dg-key",
			APIFormat:    "deepgram",
			AutoDiscover: &autoDiscoverOff,
		}
		cfg.Providers["cartesia"] = config.ProviderConfig{
			BaseURL:      ctUpstream.URL,
			APIKey:       "platform-ct-key",
			APIFormat:    "cartesia",
			AutoDiscover: &autoDiscoverOff,
		}
		tenantStore := tenant.NewStore()
		tenantStore.Set("org-ag", &tenant.OrgConfig{
			Providers: map[string]*tenant.ProviderConfig{
				"deepgram": {APIKey: "org-ag-dg-key", APIFormat: "deepgram", Enabled: true},
				"cartesia": {APIKey: "org-ag-ct-key", APIFormat: "cartesia", Enabled: true},
			},
		})
		_, gateway := newSpeechBYOKGateway(t, cfg, tenantStore)

		// Deepgram handshake for deepgram/nova-3 (not in access group) is refused 403 before dial.
		dgConn, dgResp, dgErr := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			http.Header{"Authorization": {"Token sk-byok-ag"}})
		if dgConn != nil {
			_ = dgConn.Close()
		}
		if dgErr == nil {
			t.Fatal("expected 403 from key_access_groups on Deepgram handshake")
		}
		dgErrResp := readSpeechError(t, dgResp, http.StatusForbidden)
		if !strings.Contains(dgErrResp.Error.Message, "not available for this API key") {
			t.Errorf("access group 403 message = %q, want not available for this API key", dgErrResp.Error.Message)
		}
		if len(getDGRecorded()) != 0 {
			t.Fatal("access-group-denied Deepgram request reached upstream")
		}

		// Cartesia frame for cartesia/sonic-3 (not in access group) is refused 1008 in AdmitModel.
		ctConn, ctResp, ctErr := dialSpeechRelay(t, gateway, "/cartesia/tts/websocket",
			http.Header{"X-API-Key": {"sk-byok-ag"}})
		if ctErr != nil {
			status := 0
			if ctResp != nil {
				status = ctResp.StatusCode
				_ = ctResp.Body.Close()
			}
			t.Fatalf("Cartesia dial = %v (HTTP %d), want 101", ctErr, status)
		}
		defer ctConn.Close()
		if err := ctConn.WriteMessage(websocket.TextMessage, []byte(`{"model_id":"sonic-3","transcript":"blocked"}`)); err != nil {
			t.Fatalf("write sonic-3: %v", err)
		}
		_ = ctConn.SetReadDeadline(time.Now().Add(3 * time.Second))
		_, _, err := ctConn.ReadMessage()
		var closeErr *websocket.CloseError
		if !errors.As(err, &closeErr) || closeErr.Code != websocket.ClosePolicyViolation {
			t.Fatalf("access group Cartesia closeErr = %v, want 1008", err)
		}
		modelsSeen, _ := getCTSeen()
		if len(modelsSeen) != 0 {
			t.Errorf("access-group-denied Cartesia model reached upstream: %v", modelsSeen)
		}
	})
}

func TestSpeechRelayOrgBYOKRealtimeGuardrails(t *testing.T) {
	autoDiscoverOff := false

	startBYOKGuardrailSetup := func(t *testing.T, vendor string, stage guardrails.Stage, orgChecks map[string]*tenant.GuardrailCheck, replies []string) (*httptest.Server, *tenant.Store, *guardrails.GuardrailPlugin, func() ([]string, []string)) {
		t.Helper()
		var mu sync.Mutex
		var received []string
		var authHeaders []string
		upgrader := websocket.Upgrader{}
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if !websocket.IsWebSocketUpgrade(r) {
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			mu.Lock()
			if vendor == "deepgram" {
				authHeaders = append(authHeaders, r.Header.Get("Authorization"))
			} else {
				authHeaders = append(authHeaders, r.Header.Get("X-API-Key"))
			}
			mu.Unlock()
			conn, err := upgrader.Upgrade(w, r, nil)
			if err != nil {
				return
			}
			defer conn.Close()
			for {
				_, data, err := conn.ReadMessage()
				if err != nil {
					return
				}
				mu.Lock()
				received = append(received, string(data))
				mu.Unlock()
				if replies != nil {
					for _, reply := range replies {
						if err := conn.WriteMessage(websocket.TextMessage, []byte(reply)); err != nil {
							return
						}
					}
					return
				}
				if err := conn.WriteMessage(websocket.TextMessage, []byte(`{"type":"ack"}`)); err != nil {
					return
				}
			}
		}))
		t.Cleanup(upstream.Close)

		cfg := config.DefaultConfig()
		cfg.Auth.Enabled = true
		cfg.Auth.Keys = []config.AuthKeyConfig{{
			Name:     "byok-gr-key",
			Key:      "sk-byok-gr",
			Owner:    "org-gr",
			KeyType:  "byok",
			Metadata: map[string]string{"org_id": "org-gr"},
		}}
		cfg.Providers[vendor] = config.ProviderConfig{
			BaseURL:      upstream.URL,
			APIKey:       "platform-" + vendor + "-key",
			APIFormat:    vendor,
			AutoDiscover: &autoDiscoverOff,
		}
		tenantStore := tenant.NewStore()
		orgCfg := &tenant.OrgConfig{
			Providers: map[string]*tenant.ProviderConfig{
				vendor: {APIKey: "org-gr-" + vendor + "-key", APIFormat: vendor, Enabled: true},
			},
		}
		if orgChecks != nil {
			orgCfg.Guardrails = &tenant.GuardrailConfig{Checks: orgChecks}
		}
		tenantStore.Set("org-gr", orgCfg)

		checks := map[string]guardrails.Guardrail{"speech-test": speechTestCheck{stage: stage}}
		grEngine := guardrails.NewEngine(config.GuardrailsConfig{DefaultTimeout: time.Second}, checks)
		policies := policy.NewStore()
		grPlugin := guardrails.NewPlugin(grEngine, checks, nil, policies, tenantStore)
		_, gateway := newSpeechBYOKGatewayWithDeps(t, cfg, tenantStore, testModelDBPtr(), grEngine, policies, grPlugin)

		snapshot := func() ([]string, []string) {
			mu.Lock()
			defer mu.Unlock()
			return append([]string(nil), received...), append([]string(nil), authHeaders...)
		}
		return gateway, tenantStore, grPlugin, snapshot
	}

	t.Run("synthesis pre-stage blocks prohibited text and forwards allowed text with org credentials", func(t *testing.T) {
		gateway, _, _, snapshot := startBYOKGuardrailSetup(t, "cartesia", guardrails.StagePre,
			map[string]*tenant.GuardrailCheck{"speech-test": {Enabled: true, Action: "block"}}, nil)

		// Allowed text reaches org upstream with org credential.
		okConn, _, err := dialSpeechRelay(t, gateway, "/cartesia/tts/websocket", http.Header{"X-API-Key": {"sk-byok-gr"}})
		if err != nil {
			t.Fatalf("allowed dial failed: %v", err)
		}
		if err := okConn.WriteMessage(websocket.TextMessage, []byte(`{"model_id":"sonic-3","transcript":"hello","context_id":"t1"}`)); err != nil {
			t.Fatalf("write allowed: %v", err)
		}
		_ = okConn.SetReadDeadline(time.Now().Add(3 * time.Second))
		if _, data, err := okConn.ReadMessage(); err != nil || string(data) != `{"type":"ack"}` {
			t.Fatalf("allowed reply = (%q, %v), want ack", data, err)
		}
		_ = okConn.Close()

		// Prohibited text closes 1008 without delivering to org upstream.
		badConn, _, err := dialSpeechRelay(t, gateway, "/cartesia/tts/websocket", http.Header{"X-API-Key": {"sk-byok-gr"}})
		if err != nil {
			t.Fatalf("blocked dial failed: %v", err)
		}
		defer badConn.Close()
		if err := badConn.WriteMessage(websocket.TextMessage, []byte(`{"model_id":"sonic-3","transcript":"prohibited","context_id":"t2"}`)); err != nil {
			t.Fatalf("write prohibited: %v", err)
		}
		requireSpeechClose(t, badConn, "realtime_guardrail_blocked")

		received, keys := snapshot()
		if len(received) != 1 || !strings.Contains(received[0], `"hello"`) {
			t.Errorf("upstream received = %v, want only allowed hello frame", received)
		}
		for _, key := range keys {
			if key != "org-gr-cartesia-key" {
				t.Errorf("upstream key = %q, want org-gr-cartesia-key", key)
			}
		}
	})

	// A session may last for hours. The time limit of an ordinary request, five
	// minutes or what the client's header asks for, ended the checks: the next
	// text then closed the session, whatever it said.
	t.Run("the checks go on after the time limit of an ordinary request", func(t *testing.T) {
		gateway, _, _, _ := startBYOKGuardrailSetup(t, "cartesia", guardrails.StagePre,
			map[string]*tenant.GuardrailCheck{"speech-test": {Enabled: true, Action: "block"}}, nil)
		conn, _, err := dialSpeechRelay(t, gateway, "/cartesia/tts/websocket",
			http.Header{"X-API-Key": {"sk-byok-gr"}, "X-Agentcc-Timeout": {"500ms"}})
		if err != nil {
			t.Fatal(err)
		}
		defer conn.Close()
		time.Sleep(700 * time.Millisecond)
		_ = conn.SetReadDeadline(time.Now().Add(3 * time.Second))
		if err := conn.WriteMessage(websocket.TextMessage, []byte(`{"model_id":"sonic-3","transcript":"hello","context_id":"t1"}`)); err != nil {
			t.Fatal(err)
		}
		if _, data, err := conn.ReadMessage(); err != nil || string(data) != `{"type":"ack"}` {
			t.Fatalf("allowed text after the limit = (%q, %v), want ack", data, err)
		}
		if err := conn.WriteMessage(websocket.TextMessage, []byte(`{"model_id":"sonic-3","transcript":"prohibited","context_id":"t2"}`)); err != nil {
			t.Fatal(err)
		}
		requireSpeechClose(t, conn, "realtime_guardrail_blocked")
	})

	t.Run("transcription post-stage blocks prohibited transcript from org upstream", func(t *testing.T) {
		final := `{"type":"Results","is_final":true,"speech_final":true,"channel":{"alternatives":[{"transcript":"prohibited"}]}}`
		gateway, _, _, snapshot := startBYOKGuardrailSetup(t, "deepgram", guardrails.StagePost,
			map[string]*tenant.GuardrailCheck{"speech-test": {Enabled: true, Action: "block"}}, []string{final})

		conn, _, err := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			http.Header{"Authorization": {"Token sk-byok-gr"}})
		if err != nil {
			t.Fatalf("dial failed: %v", err)
		}
		defer conn.Close()
		if err := conn.WriteMessage(websocket.BinaryMessage, []byte{0, 0}); err != nil {
			t.Fatalf("write audio: %v", err)
		}
		requireSpeechClose(t, conn, "realtime_guardrail_blocked")

		_, auths := snapshot()
		if len(auths) != 1 || auths[0] != "Token org-gr-deepgram-key" {
			t.Errorf("upstream auths = %v, want [Token org-gr-deepgram-key]", auths)
		}
	})

	t.Run("unsupported blocking stage returns 403 realtime_guardrail_unsupported before dialing org upstream", func(t *testing.T) {
		gateway, _, _, snapshot := startBYOKGuardrailSetup(t, "deepgram", guardrails.StagePre,
			map[string]*tenant.GuardrailCheck{"speech-test": {Enabled: true, Action: "block"}}, nil)

		conn, resp, err := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			http.Header{"Authorization": {"Token sk-byok-gr"}})
		if conn != nil {
			_ = conn.Close()
		}
		if err == nil {
			t.Fatal("expected 403 realtime_guardrail_unsupported")
		}
		errResp := readSpeechError(t, resp, http.StatusForbidden)
		if errResp.Error.Code != "realtime_guardrail_unsupported" {
			t.Errorf("403 code = %q, want realtime_guardrail_unsupported", errResp.Error.Code)
		}
		_, auths := snapshot()
		if len(auths) != 0 {
			t.Fatalf("unsupported guardrail stage dialed org upstream: %v", auths)
		}
	})

	t.Run("org guardrail revision reload terminates active BYOK session on next frame", func(t *testing.T) {
		gateway, tenantStore, grPlugin, snapshot := startBYOKGuardrailSetup(t, "cartesia", guardrails.StagePre, nil, nil)

		conn, _, err := dialSpeechRelay(t, gateway, "/cartesia/tts/websocket", http.Header{"X-API-Key": {"sk-byok-gr"}})
		if err != nil {
			t.Fatalf("dial failed: %v", err)
		}
		defer conn.Close()
		first := `{"model_id":"sonic-3","transcript":"before-reload"}`
		if err := conn.WriteMessage(websocket.TextMessage, []byte(first)); err != nil {
			t.Fatalf("write first: %v", err)
		}
		_ = conn.SetReadDeadline(time.Now().Add(3 * time.Second))
		if _, data, err := conn.ReadMessage(); err != nil || string(data) != `{"type":"ack"}` {
			t.Fatalf("first reply = (%q, %v), want ack", data, err)
		}

		// Publish new guardrail revision for org-gr and invalidate dynamic cache.
		updated := *tenantStore.Get("org-gr")
		updated.Guardrails = &tenant.GuardrailConfig{
			Checks: map[string]*tenant.GuardrailCheck{"speech-test": {Enabled: true, Action: "block"}},
		}
		tenantStore.Set("org-gr", &updated)
		grPlugin.InvalidateDynamicCache("org-gr")

		if err := conn.WriteMessage(websocket.TextMessage, []byte(`{"model_id":"sonic-3","transcript":"after-reload"}`)); err != nil {
			t.Fatalf("write second: %v", err)
		}
		requireSpeechClose(t, conn, "guardrail_unavailable")

		received, _ := snapshot()
		if len(received) != 1 || received[0] != first {
			t.Errorf("upstream received = %v, want only pre-reload frame", received)
		}
	})
}

func TestSpeechRelayOrgBYOKAttributionMeteringCostAndDialErrors(t *testing.T) {
	autoDiscoverOff := false
	const orgSecretKey = "org-secret-deepgram-987654"

	t.Run("records custom provider attribution, org_provider metadata, metering, and cost", func(t *testing.T) {
		upstream, _ := startRecordingSpeechUpstream(t)

		charPrice := 0.0001
		db := modeldb.New(modeldb.BundledModels, map[string]modeldb.ModelOverride{
			"cartesia/sonic-3": {Pricing: &modeldb.PricingOverride{InputPerCharacter: &charPrice}},
		})
		var dbPtr atomic.Pointer[modeldb.ModelDB]
		dbPtr.Store(db)

		cfg := config.DefaultConfig()
		cfg.Auth.Enabled = true
		cfg.Auth.Keys = []config.AuthKeyConfig{
			{
				Name:     "byok-metered",
				Key:      "sk-byok-metered",
				Owner:    "org-meter",
				KeyType:  "byok",
				Metadata: map[string]string{"org_id": "org-meter"},
			},
			{
				Name:     "internal-metered",
				Key:      "sk-internal-metered",
				Owner:    "platform",
				KeyType:  "internal",
				Metadata: map[string]string{"org_id": "org-meter"},
			},
		}
		cfg.Providers["deepgram"] = config.ProviderConfig{
			BaseURL:      upstream.URL,
			APIKey:       "platform-deepgram-key",
			APIFormat:    "deepgram",
			AutoDiscover: &autoDiscoverOff,
		}
		cfg.Providers["deepgram-prod"] = config.ProviderConfig{
			BaseURL:      upstream.URL,
			APIKey:       "unused-yaml-key",
			APIFormat:    "deepgram",
			AutoDiscover: &autoDiscoverOff,
		}
		cfg.Providers["cartesia"] = config.ProviderConfig{
			BaseURL:      upstream.URL,
			APIKey:       "platform-cartesia-key",
			APIFormat:    "cartesia",
			AutoDiscover: &autoDiscoverOff,
		}

		tenantStore := tenant.NewStore()
		tenantStore.Set("org-meter", &tenant.OrgConfig{
			Providers: map[string]*tenant.ProviderConfig{
				"deepgram-prod": {APIKey: "org-dg-prod-key", APIFormat: "deepgram", Enabled: true},
				"cartesia":      {APIKey: "org-ct-key", APIFormat: "cartesia", Enabled: true},
			},
		})

		cost := costplugin.New(true, dbPtr.Load, tenantStore, nil)
		capture := newSpeechCapturePlugin()
		srv, gateway := newSpeechBYOKGatewayWithDeps(t, cfg, tenantStore, &dbPtr, nil, nil, cost, capture)
		cost.SetPriceTables(srv.PriceTableName)

		// 1. Deepgram BYOK custom provider ID ("deepgram-prod"): send 1 second of linear16/16kHz (32000 bytes).
		dgConn, _, err := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			http.Header{"Authorization": {"Token sk-byok-metered"}})
		if err != nil {
			t.Fatalf("Deepgram BYOK dial failed: %v", err)
		}
		if err := dgConn.WriteMessage(websocket.BinaryMessage, make([]byte, 32000)); err != nil {
			t.Fatalf("WriteMessage(audio): %v", err)
		}
		_ = dgConn.SetReadDeadline(time.Now().Add(3 * time.Second))
		if _, _, err := dgConn.ReadMessage(); err != nil {
			t.Fatalf("ReadMessage(audio echo): %v", err)
		}
		_ = dgConn.Close()

		dgSnap := capture.waitNext(t)
		if dgSnap.provider != "deepgram-prod" {
			t.Errorf("Deepgram BYOK rc.Provider = %q, want deepgram-prod", dgSnap.provider)
		}
		if dgSnap.orgProvider != "true" {
			t.Errorf("Deepgram BYOK org_provider = %q, want true", dgSnap.orgProvider)
		}
		if dgSnap.servedBy == nil {
			t.Error("Deepgram BYOK rc.ServedBy = nil, want provider instance")
		}
		if secs, err := strconv.ParseFloat(dgSnap.audioSeconds, 64); err != nil || secs != 1.0 {
			t.Errorf("Deepgram BYOK audio_seconds = %q (err=%v), want 1.0", dgSnap.audioSeconds, err)
		}
		if parsedCost, err := strconv.ParseFloat(dgSnap.cost, 64); err != nil || parsedCost <= 0 {
			t.Errorf("Deepgram BYOK cost = %q (err=%v), want > 0", dgSnap.cost, err)
		}

		// 2. Cartesia BYOK synthesis: send 11 characters, verify model, voice, input_characters, and cost.
		ctConn, _, err := dialSpeechRelay(t, gateway, "/cartesia/tts/websocket",
			http.Header{"X-API-Key": {"sk-byok-metered"}})
		if err != nil {
			t.Fatalf("Cartesia BYOK dial failed: %v", err)
		}
		if err := ctConn.WriteMessage(websocket.TextMessage, []byte(`{"model_id":"sonic-3","transcript":"hello world","voice":{"id":"v-test"}}`)); err != nil {
			t.Fatalf("WriteMessage(cartesia): %v", err)
		}
		_ = ctConn.SetReadDeadline(time.Now().Add(3 * time.Second))
		if _, _, err := ctConn.ReadMessage(); err != nil {
			t.Fatalf("ReadMessage(cartesia echo): %v", err)
		}
		_ = ctConn.Close()

		ctSnap := capture.waitNext(t)
		if ctSnap.provider != "cartesia" || ctSnap.orgProvider != "true" || ctSnap.servedBy == nil {
			t.Errorf("Cartesia BYOK attribution = (provider=%q, org_provider=%q, servedBy=%v)",
				ctSnap.provider, ctSnap.orgProvider, ctSnap.servedBy != nil)
		}
		if ctSnap.model != "cartesia/sonic-3" || ctSnap.voice != "v-test" || ctSnap.inputCharacters != "11" {
			t.Errorf("Cartesia BYOK metering = (model=%q, voice=%q, chars=%q)",
				ctSnap.model, ctSnap.voice, ctSnap.inputCharacters)
		}
		if ctSnap.cost != "0.001100" {
			t.Errorf("Cartesia BYOK cost = %q, want 0.001100", ctSnap.cost)
		}

		// 3. Internal/platform key does NOT set org_provider metadata.
		platConn, _, err := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			http.Header{"Authorization": {"Token sk-internal-metered"}})
		if err != nil {
			t.Fatalf("Internal dial failed: %v", err)
		}
		_ = platConn.Close()

		platSnap := capture.waitNext(t)
		if platSnap.provider != "deepgram" || platSnap.orgProvider != "" || platSnap.servedBy == nil {
			t.Errorf("Platform attribution = (provider=%q, org_provider=%q, servedBy=%v), want (deepgram, '', non-nil)",
				platSnap.provider, platSnap.orgProvider, platSnap.servedBy != nil)
		}
	})

	t.Run("speechDialError maps statuses cleanly and scrubs echoed org secret", func(t *testing.T) {
		var upstreamStatus atomic.Int32
		var upstreamBody atomic.Value
		upstreamBody.Store("")

		failingUpstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(int(upstreamStatus.Load()))
			_, _ = io.WriteString(w, upstreamBody.Load().(string))
		}))
		defer failingUpstream.Close()

		cfg := config.DefaultConfig()
		cfg.Auth.Enabled = true
		cfg.Auth.Keys = []config.AuthKeyConfig{
			{
				Name:     "byok-fail",
				Key:      "sk-byok-fail",
				Owner:    "org-fail",
				KeyType:  "byok",
				Metadata: map[string]string{"org_id": "org-fail"},
			},
			{
				Name:    "internal-fail",
				Key:     "sk-internal-fail",
				Owner:   "platform",
				KeyType: "internal",
			},
		}
		cfg.Providers["deepgram"] = config.ProviderConfig{
			BaseURL:      failingUpstream.URL,
			APIKey:       "platform-deepgram-key",
			APIFormat:    "deepgram",
			AutoDiscover: &autoDiscoverOff,
		}
		tenantStore := tenant.NewStore()
		tenantStore.Set("org-fail", &tenant.OrgConfig{
			Providers: map[string]*tenant.ProviderConfig{
				"deepgram": {APIKey: orgSecretKey, APIFormat: "deepgram", Enabled: true},
			},
		})
		capture := newSpeechCapturePlugin()
		_, gateway := newSpeechBYOKGateway(t, cfg, tenantStore, capture)

		cases := []struct {
			name         string
			clientKey    string
			upstreamCode int
			body         string
			wantStatus   int
			wantCode     string
		}{
			{
				name:         "BYOK 400 passthrough",
				clientKey:    "sk-byok-fail",
				upstreamCode: http.StatusBadRequest,
				body:         "unsupported model parameter",
				wantStatus:   http.StatusBadRequest,
				wantCode:     "provider_400",
			},
			{
				name:         "BYOK 401 preserves 401 and scrubs echoed org key",
				clientKey:    "sk-byok-fail",
				upstreamCode: http.StatusUnauthorized,
				body:         "invalid vendor credential: " + orgSecretKey,
				wantStatus:   http.StatusUnauthorized,
				wantCode:     "provider_401",
			},
			{
				name:         "BYOK 403 preserves 403",
				clientKey:    "sk-byok-fail",
				upstreamCode: http.StatusForbidden,
				body:         "project forbidden",
				wantStatus:   http.StatusForbidden,
				wantCode:     "provider_403",
			},
			{
				name:         "platform 401 maps to 502 provider_401",
				clientKey:    "sk-internal-fail",
				upstreamCode: http.StatusUnauthorized,
				body:         "platform key rejected",
				wantStatus:   http.StatusBadGateway,
				wantCode:     "provider_401",
			},
			{
				name:         "platform 403 maps to 502 provider_403",
				clientKey:    "sk-internal-fail",
				upstreamCode: http.StatusForbidden,
				body:         "platform key forbidden",
				wantStatus:   http.StatusBadGateway,
				wantCode:     "provider_403",
			},
			{
				name:         "BYOK 500 maps to 502 provider_500",
				clientKey:    "sk-byok-fail",
				upstreamCode: http.StatusInternalServerError,
				body:         "",
				wantStatus:   http.StatusBadGateway,
				wantCode:     "provider_500",
			},
		}

		for _, testCase := range cases {
			t.Run(testCase.name, func(t *testing.T) {
				upstreamStatus.Store(int32(testCase.upstreamCode))
				upstreamBody.Store(testCase.body)

				conn, resp, err := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
					http.Header{"Authorization": {"Token " + testCase.clientKey}})
				if conn != nil {
					_ = conn.Close()
				}
				if err == nil {
					t.Fatalf("expected HTTP %d", testCase.wantStatus)
				}
				errResp := readSpeechError(t, resp, testCase.wantStatus)
				if errResp.Error.Code != testCase.wantCode {
					t.Errorf("error.code = %q, want %q", errResp.Error.Code, testCase.wantCode)
				}
				if strings.Contains(errResp.Error.Message, orgSecretKey) {
					t.Errorf("HTTP error body leaked org secret key: %q", errResp.Error.Message)
				}
				snap := capture.waitNext(t)
				if snap.servedBy != nil {
					t.Errorf("failed dial set rc.ServedBy = %v, want nil", snap.servedBy)
				}
				if strings.Contains(snap.loggedError, orgSecretKey) || strings.Contains(snap.redactedError, orgSecretKey) {
					t.Errorf("post-plugin logged/redacted error leaked org secret: logged=%q redacted=%q",
						snap.loggedError, snap.redactedError)
				}
			})
		}

		// Close upstream so DialContext returns resp == nil -> 502 provider_error.
		failingUpstream.Close()
		conn, resp, err := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			http.Header{"Authorization": {"Token sk-byok-fail"}})
		if conn != nil {
			_ = conn.Close()
		}
		if err == nil {
			t.Fatal("expected 502 when upstream is unreachable")
		}
		errResp := readSpeechError(t, resp, http.StatusBadGateway)
		if errResp.Error.Code != "provider_502" {
			t.Errorf("unreachable error.code = %q, want provider_502", errResp.Error.Code)
		}
		snap := capture.waitNext(t)
		if snap.servedBy != nil {
			t.Errorf("unreachable dial set rc.ServedBy = %v, want nil", snap.servedBy)
		}
	})
}

func TestSpeechRelayPreAuthAndValidationErrors(t *testing.T) {
	upstream, getRecorded := startRecordingSpeechUpstream(t)
	autoDiscoverOff := false

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:     "org-valid",
		Key:      "sk-org-valid",
		Owner:    "org-valid",
		KeyType:  "byok",
		Metadata: map[string]string{"org_id": "org-valid"},
	}}
	cfg.Providers["deepgram"] = config.ProviderConfig{
		BaseURL:      upstream.URL,
		APIKey:       "platform-deepgram-key",
		APIFormat:    "deepgram",
		AutoDiscover: &autoDiscoverOff,
	}
	tenantStore := tenant.NewStore()
	tenantStore.Set("org-valid", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"deepgram": {APIKey: "org-valid-dg-key", APIFormat: "deepgram", Enabled: true},
		},
	})
	capture := newSpeechCapturePlugin()
	_, gateway := newSpeechBYOKGateway(t, cfg, tenantStore, capture)

	t.Run("browser Origin header returns 403", func(t *testing.T) {
		conn, resp, err := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
			http.Header{"Authorization": {"Token sk-org-valid"}, "Origin": {"https://browser.example"}})
		if conn != nil {
			_ = conn.Close()
		}
		if err == nil {
			t.Fatal("expected 403 for browser Origin header")
		}
		errResp := readSpeechError(t, resp, http.StatusForbidden)
		if !strings.Contains(errResp.Error.Message, "browser origins are refused") {
			t.Errorf("Origin 403 message = %q", errResp.Error.Message)
		}
	})

	t.Run("plain HTTP GET without WebSocket upgrade returns 400 websocket_required", func(t *testing.T) {
		req, err := http.NewRequest(http.MethodGet, gateway.URL+"/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000", nil)
		if err != nil {
			t.Fatalf("NewRequest(): %v", err)
		}
		req.Header.Set("Authorization", "Token sk-org-valid")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("Do(): %v", err)
		}
		errResp := readSpeechError(t, resp, http.StatusBadRequest)
		if errResp.Error.Code != "websocket_required" {
			t.Errorf("non-WS error.code = %q, want websocket_required", errResp.Error.Code)
		}
	})

	t.Run("unmeterable transcription audio returns 400 with rc.Provider attributed", func(t *testing.T) {
		conn, resp, err := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3",
			http.Header{"Authorization": {"Token sk-org-valid"}})
		if conn != nil {
			_ = conn.Close()
		}
		if err == nil {
			t.Fatal("expected 400 unmeterable_audio")
		}
		errResp := readSpeechError(t, resp, http.StatusBadRequest)
		if errResp.Error.Code != "unmeterable_audio" {
			t.Errorf("unmeterable error.code = %q, want unmeterable_audio", errResp.Error.Code)
		}
		snap := capture.waitNext(t)
		if snap.provider != "deepgram" || snap.orgProvider != "true" {
			t.Errorf("unmeterable_audio attribution = (provider=%q, org_provider=%q), want (deepgram, true)",
				snap.provider, snap.orgProvider)
		}
		if snap.servedBy != nil {
			t.Errorf("unmeterable_audio set rc.ServedBy = %v, want nil", snap.servedBy)
		}
	})

	if len(getRecorded()) != 0 {
		t.Fatalf("pre-auth/validation errors reached upstream: %+v", getRecorded())
	}
}

type syncedLogBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncedLogBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncedLogBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func TestSpeechRelayOrgBYOKBuildFailureLogsRedactedCauseAndReturnsSanitizedError(t *testing.T) {
	const (
		saSecret       = "org-sa-private-secret-999999"
		userinfoSecret = "org-url-userinfo-pass-888888"
	)

	cases := []struct {
		name           string
		providerCfg    *tenant.ProviderConfig
		wantLogSubstr  string
		forbidInOutput string
	}{
		{
			name: "missing api_key with service account credentials logs api_key is required",
			providerCfg: &tenant.ProviderConfig{
				ServiceAccountJSON: `{"type":"service_account","private_key":"` + saSecret + `"}`,
				APIFormat:          "deepgram",
				Enabled:            true,
			},
			wantLogSubstr:  "api_key is required",
			forbidInOutput: saSecret,
		},
		{
			name: "base_url with userinfo logs userinfo rejection without leaking password",
			providerCfg: &tenant.ProviderConfig{
				APIKey:    "org-dg-key",
				BaseURL:   "https://user:" + userinfoSecret + "@203.0.113.10",
				APIFormat: "deepgram",
				Enabled:   true,
			},
			wantLogSubstr:  "base_url must not include userinfo",
			forbidInOutput: userinfoSecret,
		},
	}

	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			logBuf := &syncedLogBuffer{}
			prevLogger := slog.Default()
			slog.SetDefault(slog.New(slog.NewTextHandler(logBuf, &slog.HandlerOptions{Level: slog.LevelWarn})))
			t.Cleanup(func() { slog.SetDefault(prevLogger) })

			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{
				Name:     "org-build-err",
				Key:      "sk-org-build-err",
				Owner:    "org-build-err",
				KeyType:  "byok",
				Metadata: map[string]string{"org_id": "org-build-err"},
			}}
			tenantStore := tenant.NewStore()
			tenantStore.Set("org-build-err", &tenant.OrgConfig{
				Providers: map[string]*tenant.ProviderConfig{
					"deepgram": testCase.providerCfg,
				},
			})

			_, gateway := newSpeechBYOKGateway(t, cfg, tenantStore)

			conn, resp, err := dialSpeechRelay(t, gateway, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000",
				http.Header{"Authorization": {"Token sk-org-build-err"}})
			if conn != nil {
				_ = conn.Close()
			}
			if err == nil {
				t.Fatal("expected 502 provider_unavailable on org provider build failure")
			}
			errResp := readSpeechError(t, resp, http.StatusBadGateway)
			if errResp.Error.Code != "provider_unavailable" {
				t.Errorf("error.code = %q, want provider_unavailable", errResp.Error.Code)
			}
			if !strings.Contains(errResp.Error.Message, "could not set that provider up") {
				t.Errorf("error.message = %q, want sanitized configuration message", errResp.Error.Message)
			}
			if strings.Contains(errResp.Error.Message, testCase.wantLogSubstr) {
				t.Errorf("caller-facing error.message leaked internal cause %q: %q", testCase.wantLogSubstr, errResp.Error.Message)
			}
			if strings.Contains(errResp.Error.Message, testCase.forbidInOutput) {
				t.Errorf("caller-facing error.message leaked secret: %q", errResp.Error.Message)
			}

			logs := logBuf.String()
			for _, want := range []string{
				"level=WARN",
				"failed to create org speech relay provider",
				"org_id=org-build-err",
				"provider=deepgram",
				"vendor=deepgram",
				testCase.wantLogSubstr,
			} {
				if !strings.Contains(logs, want) {
					t.Errorf("WARN logs missing %q; got:\n%s", want, logs)
				}
			}
			if strings.Contains(logs, testCase.forbidInOutput) {
				t.Errorf("WARN logs leaked secret %q:\n%s", testCase.forbidInOutput, logs)
			}
		})
	}
}
