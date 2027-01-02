package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	videoprov "github.com/futureagi/agentcc-gateway/internal/providers/video"
	"github.com/futureagi/agentcc-gateway/internal/providers/video/videotest"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/video"
	"github.com/futureagi/agentcc-gateway/internal/video/artifacts"
	"github.com/futureagi/agentcc-gateway/internal/video/capability"
	"github.com/futureagi/agentcc-gateway/internal/video/lifecycle"
)

func makeModalitiesWAV(seconds int) []byte {
	sampleRate := uint32(16000)
	channels := uint16(1)
	bitsPerSample := uint16(16)
	dataSize := uint32(seconds) * sampleRate * uint32(channels) * uint32(bitsPerSample/8)
	buf := make([]byte, 44+dataSize)
	copy(buf[0:4], "RIFF")
	binary.LittleEndian.PutUint32(buf[4:8], 36+dataSize)
	copy(buf[8:12], "WAVE")
	copy(buf[12:16], "fmt ")
	binary.LittleEndian.PutUint32(buf[16:20], 16)
	binary.LittleEndian.PutUint16(buf[20:22], 1)
	binary.LittleEndian.PutUint16(buf[22:24], channels)
	binary.LittleEndian.PutUint32(buf[24:28], sampleRate)
	binary.LittleEndian.PutUint32(buf[28:32], sampleRate*uint32(channels)*uint32(bitsPerSample/8))
	binary.LittleEndian.PutUint16(buf[32:34], channels*(bitsPerSample/8))
	binary.LittleEndian.PutUint16(buf[34:36], bitsPerSample)
	copy(buf[36:40], "data")
	binary.LittleEndian.PutUint32(buf[40:44], dataSize)
	return buf
}

func makeMultipartAudio(t *testing.T, model string, audio []byte, filename string) (*bytes.Buffer, string) {
	t.Helper()
	var buf bytes.Buffer
	w := multipart.NewWriter(&buf)
	_ = w.WriteField("model", model)
	part, err := w.CreateFormFile("file", filename)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := part.Write(audio); err != nil {
		t.Fatal(err)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	return &buf, w.FormDataContentType()
}

type modalityUpstream struct {
	server *httptest.Server
	calls  atomic.Int64
	lastMu chan struct{}
	model  atomic.Value
	path   atomic.Value
	auth   atomic.Value
	body   atomic.Value
	next   func(w http.ResponseWriter, r *http.Request)
}

func newModalityUpstream(t *testing.T, handler func(w http.ResponseWriter, r *http.Request)) *modalityUpstream {
	t.Helper()
	u := &modalityUpstream{next: handler}
	u.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		u.calls.Add(1)
		u.path.Store(r.URL.Path)
		u.auth.Store(r.Header.Get("Authorization"))
		if strings.HasPrefix(r.Header.Get("Content-Type"), "application/json") {
			b, _ := io.ReadAll(r.Body)
			u.body.Store(string(b))
			r.Body = io.NopCloser(bytes.NewReader(b))
			var meta struct {
				Model string `json:"model"`
			}
			if json.Unmarshal(b, &meta) == nil && meta.Model != "" {
				u.model.Store(meta.Model)
			}
		}
		u.next(w, r)
	}))
	t.Cleanup(u.server.Close)
	return u
}

func newModalitiesTestGateway(t *testing.T, orgCfg *tenant.OrgConfig, upstream *modalityUpstream, providerName, apiFormat, catalogSource string, catModels map[string]*catalog.Model, extra ...func(*config.Config)) *managedTestGateway {
	t.Helper()
	off := false
	g := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{
		configure: func(cfg *config.Config) {
			cfg.Providers[providerName] = config.ProviderConfig{
				BaseURL:      upstream.server.URL,
				APIKey:       "fagi-managed-key",
				APIFormat:    apiFormat,
				Type:         catalogSource,
				Managed:      true,
				AutoDiscover: &off,
			}
			for _, fn := range extra {
				if fn != nil {
					fn(cfg)
				}
			}
		},
	})
	g.srv.handlers.catalog.Put(&catalog.Snapshot{
		ProviderID:    providerName,
		Source:        catalog.OriginPriceCard,
		CatalogSource: catalogSource,
		FetchedAt:     time.Now(),
		Models:        catModels,
	})
	g.srv.RefreshModelDB()
	return g
}

func assertSettlementReplayIdempotent(t *testing.T, g *managedTestGateway, org, reqID string, finalMicros int64) {
	t.Helper()
	if reqID == "" {
		t.Fatal("missing x-agentcc-request-id for settlement replay check")
	}
	beforeAcct := g.account(t, org)
	beforeOutbox := len(g.outbox(org))
	res, err := g.ledger.Settle(context.Background(), org, reqID, billing.Settlement{BilledMicros: finalMicros})
	if err != nil {
		t.Fatalf("replay Settle(%s): %v", reqID, err)
	}
	if res.Applied {
		t.Fatalf("replay Settle(%s) Applied=true, want false (0 double-booking)", reqID)
	}
	afterAcct := g.account(t, org)
	if afterAcct.SpentMicros != beforeAcct.SpentMicros || afterAcct.HeldMicros != 0 {
		t.Fatalf("replay Settle(%s) changed account: before=%+v after=%+v", reqID, beforeAcct, afterAcct)
	}
	if got := len(g.outbox(org)); got != beforeOutbox {
		t.Fatalf("replay Settle(%s) appended outbox record: before=%d after=%d", reqID, beforeOutbox, got)
	}
}

func TestManagedEmbeddingsLifecycleAndGuardrails(t *testing.T) {
	mode := "ok"
	up := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		switch mode {
		case "error400":
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"error":{"message":"invalid input","type":"invalid_request_error"}}`))
		case "missing_usage":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"object":"list","model":"openai/text-embedding-3-small","data":[{"object":"embedding","index":0,"embedding":[0.1,0.2]}]}`))
		case "reported_cost":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"object":"list","model":"openai/text-embedding-3-small","data":[{"object":"embedding","index":0,"embedding":[0.1,0.2]}],"usage":{"prompt_tokens":1000,"total_tokens":1000,"cost":0.002}}`))
		default:
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"object":"list","model":"openai/text-embedding-3-small","data":[{"object":"embedding","index":0,"embedding":[0.1,0.2]}],"usage":{"prompt_tokens":1000,"total_tokens":1000}}`))
		}
	})
	catModels := map[string]*catalog.Model{
		"openai/text-embedding-3-small": {
			ID: "openai/text-embedding-3-small", Mode: modeldb.ModeEmbedding,
			OutputModalities: []string{"embeddings"},
			Prices:           catalog.Prices{Prompt: 1e-6},
			Endpoints:        []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 1e-6}}},
		},
	}
	g := newModalitiesTestGateway(t, managedOptIn(), up, "managed-emb", "openai", catalog.SourcePriceCard, catModels)
	g.ledger.SetMicros("org-m", auth.USDToMicros(5))

	post := func(body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/embeddings", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// 1. Happy path: 1000 tokens * $1e-6 = 1000 micros; +5% markup = 1050 micros.
	w := post(`{"model":"openai/text-embedding-3-small","input":"hello world"}`)
	if w.Code != http.StatusOK {
		t.Fatalf("happy embedding: %d %s", w.Code, w.Body.String())
	}
	if got := w.Header().Get("x-agentcc-billing-mode"); got != "managed" {
		t.Errorf("billing-mode = %q, want managed", got)
	}
	acct := g.account(t, "org-m")
	if acct.HeldMicros != 0 || acct.SpentMicros != 1050 {
		t.Fatalf("after happy embedding: acct=%+v, want Held=0 Spent=1050", acct)
	}

	// 2. Upstream reported cost ($0.002 = 2000 micros -> +5% = 2100 micros).
	mode = "reported_cost"
	w = post(`{"model":"openai/text-embedding-3-small","input":"hello reported"}`)
	if w.Code != http.StatusOK {
		t.Fatalf("reported cost embedding: %d %s", w.Code, w.Body.String())
	}
	acct = g.account(t, "org-m")
	if acct.HeldMicros != 0 || acct.SpentMicros != 1050+2100 {
		t.Fatalf("after reported cost embedding: acct=%+v, want Held=0 Spent=3150", acct)
	}

	// 3. Missing usage on managed settles at hold (never free-rides at $0).
	mode = "missing_usage"
	beforeMissing := g.account(t, "org-m").SpentMicros
	w = post(`{"model":"openai/text-embedding-3-small","input":"missing usage"}`)
	if w.Code != http.StatusOK {
		t.Fatalf("missing_usage embedding: %d %s", w.Code, w.Body.String())
	}
	afterMissing := g.account(t, "org-m")
	if afterMissing.HeldMicros != 0 || afterMissing.SpentMicros <= beforeMissing {
		t.Fatalf("missing usage must charge hold: before=%d after=%+v", beforeMissing, afterMissing)
	}

	// 4. Upstream 400 error (ProviderRejected=true) voids hold (0 incremental spend).
	mode = "error400"
	beforeErr := g.account(t, "org-m").SpentMicros
	w = post(`{"model":"openai/text-embedding-3-small","input":"bad"}`)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("error400 embedding: %d %s", w.Code, w.Body.String())
	}
	afterErr := g.account(t, "org-m")
	if afterErr.HeldMicros != 0 || afterErr.SpentMicros != beforeErr {
		t.Fatalf("400 error leaked hold/spend: before=%d after=%+v", beforeErr, afterErr)
	}

	// 5. Settlement replay idempotency = 0 double-booking.
	mode = "ok"
	beforeIdem := g.account(t, "org-m").SpentMicros
	wIdem := post(`{"model":"openai/text-embedding-3-small","input":"idem"}`)
	if wIdem.Code != http.StatusOK {
		t.Fatalf("idempotent embedding: %d %s", wIdem.Code, wIdem.Body.String())
	}
	if got := g.account(t, "org-m").SpentMicros; got != beforeIdem+1050 {
		t.Errorf("embedding spend = %d, want %d", got, beforeIdem+1050)
	}
	assertSettlementReplayIdempotent(t, g, "org-m", wIdem.Header().Get("x-agentcc-request-id"), 1050)

	// 6. $0 balance -> 402 with 0 spend and 0 upstream calls.
	g.ledger.SetMicros("org-m", 0)
	callsBeforeZero := up.calls.Load()
	spentBeforeZero := g.account(t, "org-m").SpentMicros
	w = post(`{"model":"openai/text-embedding-3-small","input":"broke"}`)
	if w.Code != http.StatusPaymentRequired {
		t.Fatalf("$0 embedding: got %d %s, want 402", w.Code, w.Body.String())
	}
	if up.calls.Load() != callsBeforeZero || g.account(t, "org-m").SpentMicros != spentBeforeZero || g.account(t, "org-m").HeldMicros != 0 {
		t.Fatalf("$0 embedding must not call upstream or spend/hold: calls=%d acct=%+v", up.calls.Load()-callsBeforeZero, g.account(t, "org-m"))
	}
}

func TestManagedImageWhiteLabelAndBYOKFirst(t *testing.T) {
	managedCalls := atomic.Int64{}
	var status int = http.StatusOK
	managedUp := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		managedCalls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		if status != http.StatusOK {
			w.WriteHeader(status)
			_, _ = w.Write([]byte(`{"error":{"message":"bad image prompt","type":"invalid_request_error"}}`))
			return
		}
		_, _ = w.Write([]byte(`{"created":1700000000,"data":[{"url":"https://img.test/1"},{"url":"https://img.test/2"}]}`))
	})
	byokUp := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"created":1700000000,"data":[{"url":"https://byok.test/1"}]}`))
	})

	orgCfg := managedOptIn()
	orgCfg.Providers = map[string]*tenant.ProviderConfig{
		"openai": {Enabled: true, APIKey: "sk-org-byok-openai", APIFormat: "openai", Models: []string{"dall-e-3"}},
	}
	catModels := map[string]*catalog.Model{
		"bfl/flux-3-image": {
			ID: "bfl/flux-3-image", Mode: modeldb.ModeImageGeneration,
			OutputModalities: []string{"image"},
			Prices:           catalog.Prices{Image: 0.04},
			Endpoints:        []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Image: 0.04}}},
		},
		"openai/dall-e-3": {
			ID: "openai/dall-e-3", Mode: modeldb.ModeImageGeneration,
			OutputModalities: []string{"image"},
			Prices:           catalog.Prices{Image: 0.04},
			Endpoints:        []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Image: 0.04}}},
		},
	}
	// Register managed provider under internal name "vercel" to prove ZERO "vercel" leakage!
	off := false
	g := newModalitiesTestGateway(t, orgCfg, managedUp, "vercel", "openai", catalog.SourcePriceCard, catModels, func(cfg *config.Config) {
		cfg.Providers["openai"] = config.ProviderConfig{
			BaseURL: byokUp.server.URL, APIKey: "fagi-global-openai", APIFormat: "openai",
			Models: []string{"dall-e-3"}, AutoDiscover: &off,
		}
	})
	g.ledger.SetMicros("org-m", auth.USDToMicros(5))

	post := func(body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/images/generations", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// 1. Managed image generation: 2 * $0.04 = 80000 micros; +5% = 84000 micros.
	w := post(`{"model":"bfl/flux-3-image","prompt":"a sunset","n":2}`)
	if w.Code != http.StatusOK {
		t.Fatalf("managed image: %d %s", w.Code, w.Body.String())
	}
	if got := w.Header().Get("x-agentcc-provider"); got != "future_agi" || strings.Contains(strings.ToLower(got), "vercel") {
		t.Errorf("x-agentcc-provider = %q, want future_agi (zero vercel leakage)", got)
	}
	acct := g.account(t, "org-m")
	if acct.HeldMicros != 0 || acct.SpentMicros != 84000 {
		t.Fatalf("after managed image: acct=%+v, want Held=0 Spent=84000", acct)
	}

	// 2. Upstream 400 error voids hold.
	status = http.StatusBadRequest
	w = post(`{"model":"bfl/flux-3-image","prompt":"rejected","n":1}`)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("rejected image: %d %s", w.Code, w.Body.String())
	}
	if strings.Contains(strings.ToLower(w.Body.String()), "vercel") {
		t.Errorf("error body leaked vercel: %s", w.Body.String())
	}
	acct = g.account(t, "org-m")
	if acct.HeldMicros != 0 || acct.SpentMicros != 84000 {
		t.Fatalf("400 image leaked spend/hold: %+v", acct)
	}

	// 3. BYOK-first: org has own openai key -> routes to BYOK upstream with org key and 0 managed spend.
	status = http.StatusOK
	byokBefore := byokUp.calls.Load()
	w = post(`{"model":"openai/dall-e-3","prompt":"byok cat","n":1}`)
	if w.Code != http.StatusOK {
		t.Fatalf("BYOK image: %d %s", w.Code, w.Body.String())
	}
	if byokUp.calls.Load() != byokBefore+1 {
		t.Fatalf("BYOK upstream calls delta = %d, want 1", byokUp.calls.Load()-byokBefore)
	}
	if gotAuth, _ := byokUp.auth.Load().(string); gotAuth != "Bearer sk-org-byok-openai" {
		t.Errorf("BYOK upstream auth = %q, want org key", gotAuth)
	}
	if w.Header().Get("x-agentcc-billing-mode") != "byok" {
		t.Errorf("BYOK billing-mode = %q, want byok", w.Header().Get("x-agentcc-billing-mode"))
	}
	if g.account(t, "org-m").SpentMicros != 84000 {
		t.Errorf("BYOK call spent managed credits: %+v", g.account(t, "org-m"))
	}

	// 4. $0 balance refuses managed image with 402 and 0 spend.
	g.ledger.SetMicros("org-m", 0)
	callsBefore := managedCalls.Load()
	w = post(`{"model":"bfl/flux-3-image","prompt":"broke","n":1}`)
	if w.Code != http.StatusPaymentRequired || managedCalls.Load() != callsBefore {
		t.Fatalf("$0 image: code=%d callsDelta=%d", w.Code, managedCalls.Load()-callsBefore)
	}
}

func TestManagedSpeechTranscriptionTranslationAndRerank(t *testing.T) {
	failNext := false
	omitAudioUsage := false
	up := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		if failNext {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"error":{"message":"rejected","type":"invalid_request_error"}}`))
			return
		}
		switch r.URL.Path {
		case "/v1/audio/speech":
			w.Header().Set("Content-Type", "audio/mpeg")
			_, _ = w.Write([]byte("ID3fakeaudio"))
		case "/v1/audio/transcriptions", "/v1/audio/translations":
			w.Header().Set("Content-Type", "application/json")
			if omitAudioUsage {
				_, _ = w.Write([]byte(`{"text":"hello"}`))
				return
			}
			_, _ = w.Write([]byte(`{"text":"hello world","usage":{"seconds":4.0}}`))
		case "/v1/rerank", "/v2/rerank":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"rr-1","results":[{"index":0,"relevance_score":0.9}]}`))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	})

	catModels := map[string]*catalog.Model{
		"openai/tts-1": {
			ID: "openai/tts-1", Mode: modeldb.ModeAudioSpeech,
			OutputModalities: []string{"audio"},
			Prices:           catalog.Prices{Prompt: 0.000015},
			Endpoints:        []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 0.000015}}},
		},
		"openai/tts-token-only": {
			ID: "openai/tts-token-only", Mode: modeldb.ModeAudioSpeech,
			OutputModalities: []string{"audio"},
			Prices:           catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
			Endpoints:        []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6}}},
		},
		"openai/whisper-1": {
			ID: "openai/whisper-1", Mode: modeldb.ModeAudioTranscription,
			OutputModalities: []string{"text"},
			Prices:           catalog.Prices{Audio: 0.0001},
			Endpoints:        []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Audio: 0.0001}}},
		},
		"cohere/rerank-v3": {
			ID: "cohere/rerank-v3", Mode: modeldb.ModeRerank,
			OutputModalities: []string{"rerank"},
			Prices:           catalog.Prices{Request: 0.002},
			Endpoints:        []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Request: 0.002}}},
		},
	}
	g := newModalitiesTestGateway(t, managedOptIn(), up, "vercel", "openai", catalog.SourcePriceCard, catModels)
	g.ledger.SetMicros("org-m", auth.USDToMicros(5))

	// 1. Speech sync: "0123456789" (10 chars) * $0.000015 = 150 micros; +5% = 158 micros.
	req := httptest.NewRequest(http.MethodPost, "/v1/audio/speech", strings.NewReader(`{"model":"openai/tts-1","input":"0123456789","voice":"alloy"}`))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("managed speech: %d %s", w.Code, w.Body.String())
	}
	if got := w.Header().Get("x-agentcc-provider"); got != "future_agi" {
		t.Errorf("speech x-agentcc-provider = %q, want future_agi", got)
	}
	acct := g.account(t, "org-m")
	if acct.HeldMicros != 0 || acct.SpentMicros != 158 {
		t.Fatalf("after speech: acct=%+v, want Held=0 Spent=158", acct)
	}

	// 2. Speech stream: settles exact 158 micros too!
	req = httptest.NewRequest(http.MethodPost, "/v1/audio/speech/stream", strings.NewReader(`{"model":"openai/tts-1","input":"0123456789","voice":"alloy"}`))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w = httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("managed speech stream: %d %s", w.Code, w.Body.String())
	}
	acct = g.account(t, "org-m")
	if acct.HeldMicros != 0 || acct.SpentMicros != 316 {
		t.Fatalf("after speech stream: acct=%+v, want Held=0 Spent=316", acct)
	}

	// 3. Token-pair speech model must fail closed (binary output cannot be metered by tokens).
	req = httptest.NewRequest(http.MethodPost, "/v1/audio/speech", strings.NewReader(`{"model":"openai/tts-token-only","input":"hi","voice":"alloy"}`))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w = httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code < http.StatusBadRequest {
		t.Fatalf("token-pair speech must fail closed, got %d", w.Code)
	}

	// 4. Transcription (4s reported * $0.0001 = 400 micros; +5% = 420 micros) + settlement replay idempotency + multipart fingerprint!
	wav := makeModalitiesWAV(4)
	bodyBuf, ct := makeMultipartAudio(t, "openai/whisper-1", wav, "clip.wav")
	beforeTrans := g.account(t, "org-m").SpentMicros
	req = httptest.NewRequest(http.MethodPost, "/v1/audio/transcriptions", bodyBuf)
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", ct)
	w = httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("managed transcription: %d %s", w.Code, w.Body.String())
	}
	if got := w.Header().Get("x-agentcc-billing-mode"); got != "managed" {
		t.Errorf("transcription billing-mode = %q, want managed", got)
	}
	acct = g.account(t, "org-m")
	if acct.HeldMicros != 0 || acct.SpentMicros != beforeTrans+420 {
		t.Fatalf("after transcription: acct=%+v, want Spent=%d", acct, beforeTrans+420)
	}
	assertSettlementReplayIdempotent(t, g, "org-m", w.Header().Get("x-agentcc-request-id"), 420)
	fp1, err := idempotencyFingerprint(audioMultipartIdempotencyBody("openai/whisper-1", "en", "", "json", wav), models.BillingModeManaged, "transcription", "ws-1")
	fp2, err2 := idempotencyFingerprint(audioMultipartIdempotencyBody("openai/whisper-1", "en", "", "json", wav), models.BillingModeManaged, "transcription", "ws-1")
	fpDiff, err3 := idempotencyFingerprint(audioMultipartIdempotencyBody("openai/whisper-1", "fr", "", "json", wav), models.BillingModeManaged, "transcription", "ws-1")
	if err != nil || err2 != nil || err3 != nil || fp1 != fp2 || fp1 == fpDiff {
		t.Fatalf("audio multipart idempotency fingerprint mismatch: err=%v/%v/%v fp1=%q fp2=%q fpDiff=%q", err, err2, err3, fp1, fp2, fpDiff)
	}

	// 5. Unmeasurable non-WAV transcription without upstream duration settles at hold (never $0 free-ride!).
	omitAudioUsage = true
	beforeUnmeas := g.account(t, "org-m").SpentMicros
	mp3Buf, mp3CT := makeMultipartAudio(t, "openai/whisper-1", make([]byte, 2000), "clip.mp3")
	req = httptest.NewRequest(http.MethodPost, "/v1/audio/transcriptions", mp3Buf)
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", mp3CT)
	w = httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("unmeasurable transcription: %d %s", w.Code, w.Body.String())
	}
	afterUnmeas := g.account(t, "org-m")
	if afterUnmeas.HeldMicros != 0 || afterUnmeas.SpentMicros <= beforeUnmeas {
		t.Fatalf("unmeasurable audio must charge hold: before=%d after=%+v", beforeUnmeas, afterUnmeas)
	}
	omitAudioUsage = false

	// 6. Translation happy path (+420 micros) and 400 rejection (voids hold).
	beforeTrl := g.account(t, "org-m").SpentMicros
	trlBuf, trlCT := makeMultipartAudio(t, "openai/whisper-1", wav, "clip.wav")
	req = httptest.NewRequest(http.MethodPost, "/v1/audio/translations", trlBuf)
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", trlCT)
	w = httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK || g.account(t, "org-m").SpentMicros != beforeTrl+420 {
		t.Fatalf("managed translation: code=%d acct=%+v", w.Code, g.account(t, "org-m"))
	}

	failNext = true
	beforeFail := g.account(t, "org-m").SpentMicros
	trlBuf2, trlCT2 := makeMultipartAudio(t, "openai/whisper-1", wav, "clip.wav")
	req = httptest.NewRequest(http.MethodPost, "/v1/audio/translations", trlBuf2)
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", trlCT2)
	w = httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusBadRequest || g.account(t, "org-m").SpentMicros != beforeFail || g.account(t, "org-m").HeldMicros != 0 {
		t.Fatalf("400 translation leaked spend/hold: code=%d acct=%+v", w.Code, g.account(t, "org-m"))
	}
	failNext = false

	// 7. Non-RerankProvider managed provider ("vercel" openai format) returns 501 with white-labeled "future_agi" & 0 hold/spend!
	beforeRerank501 := g.account(t, "org-m").SpentMicros
	req = httptest.NewRequest(http.MethodPost, "/v1/rerank", strings.NewReader(`{"model":"cohere/rerank-v3","query":"cats","documents":["a"]}`))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w = httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusNotImplemented {
		t.Fatalf("non-rerank provider: got %d %s, want 501", w.Code, w.Body.String())
	}
	if strings.Contains(strings.ToLower(w.Body.String()), "vercel") || !strings.Contains(w.Body.String(), "future_agi") {
		t.Errorf("rerank 501 leaked vercel or missed future_agi label: %s", w.Body.String())
	}
	if g.account(t, "org-m").SpentMicros != beforeRerank501 || g.account(t, "org-m").HeldMicros != 0 {
		t.Fatalf("rerank 501 leaked spend/hold: %+v", g.account(t, "org-m"))
	}

	// 8. Cohere-format managed RerankProvider: reserves & settles exact $0.002 * 1.05 = 2100 micros!
	gCohere := newModalitiesTestGateway(t, managedOptIn(), up, "managed-cohere", "cohere", catalog.SourcePriceCard, map[string]*catalog.Model{
		"cohere/rerank-v3": catModels["cohere/rerank-v3"],
	})
	gCohere.ledger.SetMicros("org-m", auth.USDToMicros(5))
	req = httptest.NewRequest(http.MethodPost, "/v1/rerank", strings.NewReader(`{"model":"cohere/rerank-v3","query":"cats","documents":["a","b"]}`))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w = httptest.NewRecorder()
	gCohere.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("managed rerank: %d %s", w.Code, w.Body.String())
	}
	acctC := gCohere.account(t, "org-m")
	if acctC.HeldMicros != 0 || acctC.SpentMicros != 2100 {
		t.Fatalf("after managed rerank: acct=%+v, want Held=0 Spent=2100", acctC)
	}
}

func TestManagedNativeResponsesLifecycleBYOKAndGuardrails(t *testing.T) {
	mode := "ok"
	managedUp := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		switch mode {
		case "error400":
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"error":{"message":"bad responses req","type":"invalid_request_error"}}`))
		case "stream":
			w.Header().Set("Content-Type", "text/event-stream")
			fl, _ := w.(http.Flusher)
			_, _ = w.Write([]byte("event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_s1\",\"object\":\"response\",\"status\":\"completed\",\"model\":\"openai/gpt-5\",\"output\":[{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"ok\"}]}],\"usage\":{\"input_tokens\":500,\"output_tokens\":200,\"total_tokens\":700}}}\n\n"))
			if fl != nil {
				fl.Flush()
			}
		default:
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"resp_1","object":"response","status":"completed","model":"openai/gpt-5","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"hello"}]}],"usage":{"input_tokens":1000,"output_tokens":500,"total_tokens":1500}}`))
		}
	})
	byokUp := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"resp_byok","object":"response","status":"completed","model":"gpt-5","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"byok"}]}],"usage":{"input_tokens":10,"output_tokens":5,"total_tokens":15}}`))
	})

	orgCfg := managedOptIn()
	orgCfg.Providers = map[string]*tenant.ProviderConfig{
		"openai": {Enabled: true, APIKey: "sk-org-byok-resp", APIFormat: "openai", Models: []string{"gpt-5"}},
	}
	catModels := map[string]*catalog.Model{
		"x-ai/grok-resp": {
			ID: "x-ai/grok-resp", Mode: modeldb.ModeChat,
			Prices:    catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
			Endpoints: []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6}}},
		},
		"openai/gpt-5": {
			ID: "openai/gpt-5", Mode: modeldb.ModeChat,
			Prices:    catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
			Endpoints: []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6}}},
		},
	}
	off := false
	g := newModalitiesTestGateway(t, orgCfg, managedUp, "vercel", "openai", catalog.SourcePriceCard, catModels, func(cfg *config.Config) {
		cfg.Providers["openai"] = config.ProviderConfig{
			BaseURL: byokUp.server.URL, APIKey: "fagi-global-openai", APIFormat: "openai",
			Models: []string{"gpt-5"}, AutoDiscover: &off,
		}
	})
	g.ledger.SetMicros("org-m", auth.USDToMicros(5))

	post := func(body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// 1. Native managed non-stream: 1000*1 + 500*2 = 2000 micros; +5% = 2100 micros.
	w := post(`{"model":"x-ai/grok-resp","input":"hi","max_output_tokens":500}`)
	if w.Code != http.StatusOK {
		t.Fatalf("managed responses: %d %s", w.Code, w.Body.String())
	}
	if got := w.Header().Get("x-agentcc-provider"); got != "future_agi" {
		t.Errorf("responses x-agentcc-provider = %q, want future_agi", got)
	}
	acct := g.account(t, "org-m")
	if acct.HeldMicros != 0 || acct.SpentMicros != 2100 {
		t.Fatalf("after managed responses: acct=%+v, want Held=0 Spent=2100", acct)
	}

	// 2. Native managed stream: 500*1 + 200*2 = 900 micros; +5% = 945 micros.
	mode = "stream"
	w = post(`{"model":"x-ai/grok-resp","input":"hi","max_output_tokens":500,"stream":true}`)
	if w.Code != http.StatusOK {
		t.Fatalf("managed responses stream: %d %s", w.Code, w.Body.String())
	}
	acct = g.account(t, "org-m")
	if acct.HeldMicros != 0 || acct.SpentMicros != 2100+945 {
		t.Fatalf("after managed responses stream: acct=%+v, want Held=0 Spent=3045", acct)
	}

	// 3. background:true stays fail-closed on managed credits (0 spend, 0 hold).
	mode = "ok"
	w = post(`{"model":"x-ai/grok-resp","input":"hi","background":true}`)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("managed background responses: got %d %s, want 400", w.Code, w.Body.String())
	}
	if g.account(t, "org-m").HeldMicros != 0 || g.account(t, "org-m").SpentMicros != 3045 {
		t.Fatalf("background responses leaked hold/spend: %+v", g.account(t, "org-m"))
	}

	// 4. Upstream 400 rejection voids hold.
	mode = "error400"
	w = post(`{"model":"x-ai/grok-resp","input":"bad","max_output_tokens":500}`)
	if w.Code != http.StatusBadRequest || g.account(t, "org-m").HeldMicros != 0 || g.account(t, "org-m").SpentMicros != 3045 {
		t.Fatalf("400 responses leaked hold/spend: code=%d acct=%+v", w.Code, g.account(t, "org-m"))
	}

	// 5. BYOK-first: org holds openai credentials -> uses org key, 0 managed spend.
	mode = "ok"
	byokBefore := byokUp.calls.Load()
	w = post(`{"model":"openai/gpt-5","input":"byok","max_output_tokens":100}`)
	if w.Code != http.StatusOK || byokUp.calls.Load() != byokBefore+1 || g.account(t, "org-m").SpentMicros != 3045 {
		t.Fatalf("BYOK-first responses failed: code=%d byokCallsDelta=%d acct=%+v", w.Code, byokUp.calls.Load()-byokBefore, g.account(t, "org-m"))
	}
	if gotAuth, _ := byokUp.auth.Load().(string); gotAuth != "Bearer sk-org-byok-resp" {
		t.Errorf("BYOK responses upstream auth = %q, want org key", gotAuth)
	}

	// 6. Settlement replay idempotency = 0 double-booking.
	wIdem := post(`{"model":"x-ai/grok-resp","input":"idem","max_output_tokens":500}`)
	if wIdem.Code != http.StatusOK || g.account(t, "org-m").SpentMicros != 3045+2100 {
		t.Fatalf("idempotent responses: code=%d acct=%+v body=%s", wIdem.Code, g.account(t, "org-m"), wIdem.Body.String())
	}
	assertSettlementReplayIdempotent(t, g, "org-m", wIdem.Header().Get("x-agentcc-request-id"), 2100)

	// 7. $0 balance -> 402 with 0 spend and 0 upstream calls.
	g.ledger.SetMicros("org-m", 0)
	callsBeforeZero := managedUp.calls.Load()
	spentBeforeZero := g.account(t, "org-m").SpentMicros
	w = post(`{"model":"x-ai/grok-resp","input":"broke","max_output_tokens":500}`)
	if w.Code != http.StatusPaymentRequired || managedUp.calls.Load() != callsBeforeZero || g.account(t, "org-m").SpentMicros != spentBeforeZero || g.account(t, "org-m").HeldMicros != 0 {
		t.Fatalf("$0 responses: code=%d calls=%d acct=%+v", w.Code, managedUp.calls.Load()-callsBeforeZero, g.account(t, "org-m"))
	}

	// Confirm BYOK-only endpoints remain excluded from managedEndpoint.
	for _, excluded := range []string{"anthropic_count_tokens", "speech_relay", "transcription_relay", "vector_stores", "assistants", "files"} {
		if managedEndpoint(&models.RequestContext{EndpointType: excluded}) {
			t.Errorf("managedEndpoint(%q) = true, want false (BYOK-only)", excluded)
		}
	}
	_ = providers.Provider(nil)
}

func TestSelfHostedInertNonChatModalities(t *testing.T) {
	up := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"object":"list","model":"text-embedding-3-small","data":[{"object":"embedding","index":0,"embedding":[0.1]}],"usage":{"prompt_tokens":10,"total_tokens":10}}`))
	})
	off := false
	cfg := config.DefaultConfig()
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: up.server.URL, APIKey: "sk-self-hosted", APIFormat: "openai",
		Models: []string{"text-embedding-3-small"}, AutoDiscover: &off,
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", reg, pipeline.NewEngine(), nil, nil, nil, nil, nil, nil, nil)
	t.Cleanup(func() { _ = srv.Shutdown(context.Background()) })

	req := httptest.NewRequest(http.MethodPost, "/v1/embeddings", strings.NewReader(`{"model":"text-embedding-3-small","input":"oss"}`))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("self-hosted embedding: %d %s", w.Code, w.Body.String())
	}
	if w.Header().Get("x-agentcc-managed-credits-remaining") != "" || w.Header().Get("x-agentcc-billing-mode") == "managed" {
		t.Errorf("self-hosted response leaked managed headers: %v", w.Header())
	}
}

func TestInternalServiceAllowlistRemainsStrictlyScoped(t *testing.T) {
	const svcToken = "modalities-internal-svc-token-strict"
	sum := sha256.Sum256([]byte(svcToken))
	t.Setenv("AGENTCC_INTERNAL_SERVICE_TOKEN_SHA256", hex.EncodeToString(sum[:]))

	up := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{}`))
	})
	off := false
	g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{
		configure: func(cfg *config.Config) {
			cfg.Security.InternalListenAddr = "127.0.0.1:8082"
			cfg.Providers["managed-any"] = config.ProviderConfig{
				BaseURL:      up.server.URL,
				APIKey:       "fagi-managed-key",
				APIFormat:    "openai",
				Type:         catalog.SourcePriceCard,
				Managed:      true,
				AutoDiscover: &off,
			}
		},
	})
	g.ledger.SetMicros("org-m", auth.USDToMicros(5))
	if g.srv.internalServer == nil {
		t.Fatal("expected internalServer to be configured")
	}
	callsBefore := up.calls.Load()

	for _, path := range []string{
		"/v1/embeddings",
		"/v1/images/generations",
		"/v1/audio/speech",
		"/v1/audio/transcriptions",
		"/v1/audio/translations",
		"/v1/rerank",
		"/v1/responses",
		"/v1/videos",
	} {
		req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(`{"model":"openai/text-embedding-3-small","input":"hi"}`))
		req.Header.Set("Authorization", "Bearer "+svcToken)
		req.Header.Set("X-Org-Id", "org-m")
		req.Header.Set("X-Workspace-Id", "ws-1")
		req.Header.Set("x-agentcc-billing-mode", models.BillingModeManaged)
		req.Header.Set("Idempotency-Key", "strict-scope-"+strings.TrimPrefix(path, "/"))
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		g.srv.internalServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusUnauthorized || !strings.Contains(w.Body.String(), "internal_service_unauthorized") {
			t.Errorf("internal :8082 %s: status=%d body=%s, want 401 internal_service_unauthorized", path, w.Code, w.Body.String())
		}
	}
	if up.calls.Load() != callsBefore {
		t.Errorf("upstream calls delta = %d, want 0", up.calls.Load()-callsBefore)
	}
	acct := g.account(t, "org-m")
	if acct.HeldMicros != 0 || acct.SpentMicros != 0 {
		t.Errorf("acct after refused :8082 calls = %+v, want 0/0", acct)
	}
}

func TestManagedNativeResponsesDisallowPromptTrainingPinning(t *testing.T) {
	managedUp := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"resp_pin","object":"response","status":"completed","model":"x-ai/grok-resp","output":[],"usage":{"input_tokens":100,"output_tokens":50,"total_tokens":150}}`))
	})
	byokUp := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"resp_byok_pin","object":"response","status":"completed","model":"gpt-5","output":[],"usage":{"input_tokens":10,"output_tokens":5,"total_tokens":15}}`))
	})

	catModels := map[string]*catalog.Model{
		"x-ai/grok-resp": {
			ID: "x-ai/grok-resp", Mode: modeldb.ModeChat,
			Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
			Endpoints: []catalog.Endpoint{{
				Source: catalog.SourceVercel, DataCollection: catalog.DataCollectionDeny,
				Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
			}},
		},
	}
	off := false
	orgDeny := &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: false},
		Providers: map[string]*tenant.ProviderConfig{
			"openai": {Enabled: true, APIKey: "sk-org-byok-pin", APIFormat: "openai", Models: []string{"gpt-5"}},
		},
	}
	g := newModalitiesTestGateway(t, orgDeny, managedUp, "vercel", "openai", catalog.SourceVercel, catModels, func(cfg *config.Config) {
		cfg.Providers["openai"] = config.ProviderConfig{
			BaseURL: byokUp.server.URL, APIKey: "fagi-global-openai", APIFormat: "openai",
			Models: []string{"gpt-5"}, AutoDiscover: &off,
		}
	})
	g.ledger.SetMicros("org-m", auth.USDToMicros(5))

	post := func(body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// 1. Default fail-closed (AllowDataCollection=false) injects disallowPromptTraining=true on native managed /v1/responses.
	w := post(`{"model":"x-ai/grok-resp","input":"no training please","max_output_tokens":100}`)
	if w.Code != http.StatusOK {
		t.Fatalf("managed responses deny: %d %s", w.Code, w.Body.String())
	}
	gotBody, _ := managedUp.body.Load().(string)
	if !strings.Contains(gotBody, `"providerOptions":{"gateway":{"disallowPromptTraining":true}}`) {
		t.Fatalf("managed native /v1/responses missing disallowPromptTraining pin; sent body = %s", gotBody)
	}

	// 2. Caller-supplied providerOptions (e.g. zeroDataRetention) is refused fail-closed with 0 upstream calls and 0 incremental spend.
	callsBefore := managedUp.calls.Load()
	spentBefore := g.account(t, "org-m").SpentMicros
	w = post(`{"model":"x-ai/grok-resp","input":"zdr","providerOptions":{"gateway":{"zeroDataRetention":true}}}`)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("caller providerOptions on managed /v1/responses: got %d %s, want 400", w.Code, w.Body.String())
	}
	if managedUp.calls.Load() != callsBefore || g.account(t, "org-m").SpentMicros != spentBefore || g.account(t, "org-m").HeldMicros != 0 {
		t.Fatalf("refused providerOptions leaked call/spend: callsDelta=%d acct=%+v", managedUp.calls.Load()-callsBefore, g.account(t, "org-m"))
	}

	// 3. BYOK /v1/responses never injects providerOptions.
	w = post(`{"model":"openai/gpt-5","input":"byok","max_output_tokens":100}`)
	if w.Code != http.StatusOK {
		t.Fatalf("BYOK responses: %d %s", w.Code, w.Body.String())
	}
	if gotBYOK, _ := byokUp.body.Load().(string); strings.Contains(gotBYOK, "providerOptions") {
		t.Errorf("BYOK /v1/responses leaked providerOptions: %s", gotBYOK)
	}

	// 4. Org with AllowDataCollection=true omits providerOptions.
	if err := g.srv.handlers.tenantStore.Set("org-m", &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: true},
	}); err != nil {
		t.Fatal(err)
	}
	w = post(`{"model":"x-ai/grok-resp","input":"allow data collection","max_output_tokens":100}`)
	if w.Code != http.StatusOK {
		t.Fatalf("managed responses allow: %d %s", w.Code, w.Body.String())
	}
	if gotAllow, _ := managedUp.body.Load().(string); strings.Contains(gotAllow, "providerOptions") {
		t.Errorf("AllowDataCollection=true /v1/responses should omit providerOptions; sent body = %s", gotAllow)
	}
}

func TestManagedEmbeddingEmptyUsageChargesHoldAndCapsOversizedReportedCost(t *testing.T) {
	mode := "empty_usage"
	up := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch mode {
		case "empty_usage":
			_, _ = w.Write([]byte(`{"object":"list","model":"openai/text-embedding-3-small","data":[{"object":"embedding","index":0,"embedding":[0.1]}],"usage":{}}`))
		case "oversized_cost":
			_, _ = w.Write([]byte(`{"object":"list","model":"openai/text-embedding-3-small","data":[{"object":"embedding","index":0,"embedding":[0.1]}],"usage":{"prompt_tokens":1000,"total_tokens":1000,"cost":999999}}`))
		}
	})
	catModels := map[string]*catalog.Model{
		"openai/text-embedding-3-small": {
			ID: "openai/text-embedding-3-small", Mode: modeldb.ModeEmbedding,
			OutputModalities: []string{"embeddings"},
			Prices:           catalog.Prices{Prompt: 1e-6},
			Endpoints:        []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 1e-6}}},
		},
	}
	g := newModalitiesTestGateway(t, managedOptIn(), up, "managed-emb", "openai", catalog.SourcePriceCard, catModels)
	g.ledger.SetMicros("org-m", auth.USDToMicros(5))

	post := func(body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/embeddings", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// 1. usage: {} (0 tokens, no reported cost) on managed token-priced embedding MUST charge hold, never $0 free-ride!
	w := post(`{"model":"openai/text-embedding-3-small","input":"hello zero usage"}`)
	if w.Code != http.StatusOK {
		t.Fatalf("empty_usage embedding: %d %s", w.Code, w.Body.String())
	}
	acct := g.account(t, "org-m")
	if acct.HeldMicros != 0 || acct.SpentMicros <= 0 {
		t.Fatalf("usage:{} free-rode at $0! acct=%+v, want SpentMicros > 0", acct)
	}

	// 2. Oversized vendor.Cost (> MaxReportedCostUSD) MUST be ignored/capped and fall back to catalog token pricing (1050 micros).
	mode = "oversized_cost"
	before := acct.SpentMicros
	w = post(`{"model":"openai/text-embedding-3-small","input":"hello huge cost"}`)
	if w.Code != http.StatusOK {
		t.Fatalf("oversized_cost embedding: %d %s", w.Code, w.Body.String())
	}
	after := g.account(t, "org-m")
	if after.HeldMicros != 0 || after.SpentMicros != before+1050 {
		t.Fatalf("oversized reported cost not capped: before=%d after=%+v, want delta=1050", before, after)
	}
}

func TestManagedNativeResponsesFailoverPinDirectionality(t *testing.T) {
	runDirection := func(t *testing.T, name string, vercelFirst bool) {
		t.Helper()
		var vercelStatus, otherStatus atomic.Int32
		if vercelFirst {
			vercelStatus.Store(http.StatusServiceUnavailable)
			otherStatus.Store(http.StatusOK)
		} else {
			vercelStatus.Store(http.StatusOK)
			otherStatus.Store(http.StatusServiceUnavailable)
		}
		vercelUp := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			if vercelStatus.Load() != http.StatusOK {
				w.WriteHeader(int(vercelStatus.Load()))
				_, _ = w.Write([]byte(`{"error":{"message":"temporary overload","type":"server_error"}}`))
				return
			}
			_, _ = w.Write([]byte(`{"id":"resp_v","object":"response","status":"completed","model":"x-ai/grok-resp","output":[],"usage":{"input_tokens":100,"output_tokens":50,"total_tokens":150}}`))
		})
		otherUp := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			if otherStatus.Load() != http.StatusOK {
				w.WriteHeader(int(otherStatus.Load()))
				_, _ = w.Write([]byte(`{"error":{"message":"temporary overload","type":"server_error"}}`))
				return
			}
			_, _ = w.Write([]byte(`{"id":"resp_o","object":"response","status":"completed","model":"x-ai/grok-resp","output":[],"usage":{"input_tokens":100,"output_tokens":50,"total_tokens":150}}`))
		})

		orgCfg := &tenant.OrgConfig{
			ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: false},
			Routing:       &tenant.RoutingConfig{FallbackEnabled: true},
		}
		first, second := "vercel", "managed-alt"
		if !vercelFirst {
			first, second = "managed-alt", "vercel"
		}
		off := false
		g := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{
			configure: func(cfg *config.Config) {
				cfg.Routing.DefaultStrategy = "weighted"
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
					"x-ai/grok-resp": {
						{Provider: first, Weight: 1000000},
						{Provider: second, Weight: 1},
					},
				}
				cfg.Routing.Failover.Enabled = true
				cfg.Routing.Failover.MaxAttempts = 2
				cfg.Providers["vercel"] = config.ProviderConfig{
					BaseURL: vercelUp.server.URL, APIKey: "fagi-v-key", APIFormat: "openai",
					Type: catalog.SourceVercel, Managed: true,
					Models: []string{"x-ai/grok-resp"}, AutoDiscover: &off,
				}
				cfg.Providers["managed-alt"] = config.ProviderConfig{
					BaseURL: otherUp.server.URL, APIKey: "fagi-alt-key", APIFormat: "openai",
					Type: catalog.SourcePriceCard, Managed: true,
					Models: []string{"x-ai/grok-resp"}, AutoDiscover: &off,
				}
			},
		})
		g.srv.handlers.catalog.Put(&catalog.Snapshot{
			ProviderID: "vercel", Source: catalog.OriginPriceCard, CatalogSource: catalog.SourceVercel, FetchedAt: time.Now(),
			Models: map[string]*catalog.Model{
				"x-ai/grok-resp": {
					ID: "x-ai/grok-resp", Mode: modeldb.ModeChat,
					Prices:    catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
					Endpoints: []catalog.Endpoint{{Source: catalog.SourceVercel, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6}}},
				},
			},
		})
		g.srv.handlers.catalog.Put(&catalog.Snapshot{
			ProviderID: "managed-alt", Source: catalog.OriginPriceCard, CatalogSource: catalog.SourcePriceCard, FetchedAt: time.Now(),
			Models: map[string]*catalog.Model{
				"x-ai/grok-resp": {
					ID: "x-ai/grok-resp", Mode: modeldb.ModeChat,
					Prices:    catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
					Endpoints: []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6}}},
				},
			},
		})
		g.srv.RefreshModelDB()
		g.ledger.SetMicros("org-m", auth.USDToMicros(5))

		req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(`{"model":"x-ai/grok-resp","input":"failover pin check","max_output_tokens":100}`))
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("%s: status=%d body=%s", name, w.Code, w.Body.String())
		}
		vBody, _ := vercelUp.body.Load().(string)
		oBody, _ := otherUp.body.Load().(string)
		if !strings.Contains(vBody, `"providerOptions":{"gateway":{"disallowPromptTraining":true}}`) {
			t.Errorf("%s: vercel hop missing disallowPromptTraining pin; body=%s", name, vBody)
		}
		if strings.Contains(oBody, "providerOptions") {
			t.Errorf("%s: non-vercel hop leaked providerOptions; body=%s", name, oBody)
		}
	}

	t.Run("vercel_to_non_vercel_strips_pin", func(t *testing.T) { runDirection(t, "vercel->other", true) })
	t.Run("non_vercel_to_vercel_injects_pin", func(t *testing.T) { runDirection(t, "other->vercel", false) })
}

func TestManagedVideoUnconfiguredModelAndManagedPolicy(t *testing.T) {
	setupVideoGateway := func(t *testing.T, orgCfg *tenant.OrgConfig) *managedTestGateway {
		t.Helper()
		g := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{})
		g.ledger.SetMicros("org-m", auth.USDToMicros(50))

		vc := config.DefaultConfig().Video
		vc.Enabled = true
		vc.Store = "memory"
		vc.AllowNonDurableStore = true
		vc.Submit.SyncWait = 0
		vc.Limits.OrgMaxActiveJobs = 100
		vc.Providers = map[string]config.VideoProviderConfig{
			"byteplus": {
				Enabled:        true,
				Models:         []string{"dreamina-seedance-2-5-260628"},
				Region:         "ap-southeast-1",
				AccountRef:     "test-acct",
				TariffRevision: capability.BytePlusRevision,
				Limits:         config.VideoProviderLimits{SubmitRPM: 1000, PollQPS: 1000, MaxActiveTasks: 100},
				Deadlines:      config.VideoProviderDeadlines{Submit: time.Minute, Read: time.Second, Run: time.Hour, Reconcile: time.Second},
				Poll:           config.VideoProviderPoll{BaseInterval: time.Second},
			},
		}
		script := videotest.Script{
			Capabilities: capability.BytePlus(),
			Submit:       videotest.JSONReply(videoprov.SubmitResult{ProviderJobID: "up-1", ProviderState: "queued", Normalized: videoprov.StateQueued}),
		}
		fake := videotest.NewFakeProvider(script)
		t.Cleanup(fake.Close)
		adapters := videoprov.NewRegistry()
		if err := adapters.Register(fake.Adapter()); err != nil {
			t.Fatal(err)
		}
		blobs, err := artifacts.NewDisk(t.TempDir(), vc.Artifacts.MaxBytes)
		if err != nil {
			t.Fatal(err)
		}
		st := video.NewMemoryStore()
		svc, err := lifecycle.New(lifecycle.Options{
			Config:                vc,
			Store:                 st,
			Adapters:              adapters,
			Artifacts:             blobs,
			Engine:                g.srv.handlers.engine,
			ManagedLedger:         g.ledger,
			RequireManagedCredits: true,
			ManagedMarkupBps:      500,
		})
		if err != nil {
			t.Fatal(err)
		}
		g.srv.handlers.videoStore = st
		g.srv.handlers.videoService = svc
		return g
	}

	postVideo := func(g *managedTestGateway, idem, model string) *httptest.ResponseRecorder {
		body := `{"model":"` + model + `","prompt":"sunrise","duration_seconds":5,"resolution":"720p","aspect_ratio":"16:9"}`
		req := httptest.NewRequest(http.MethodPost, "/v1/videos", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Idempotency-Key", idem)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// 1. Non-opted-in org calling an UNCONFIGURED bogus model must NOT get future_agi_credits_off!
	gOff := setupVideoGateway(t, &tenant.OrgConfig{})
	wBogus := postVideo(gOff, "vid-bogus-1", "fake/nonexistent-video")
	if strings.Contains(wBogus.Body.String(), "future_agi_credits_off") {
		t.Fatalf("bogus unconfigured video model wrongly returned future_agi_credits_off: status=%d body=%s", wBogus.Code, wBogus.Body.String())
	}
	// Non-opted-in org calling a CONFIGURED model without BYOK still gets 403 future_agi_credits_off.
	wConfigured := postVideo(gOff, "vid-off-1", "byteplus/dreamina-seedance-2-5-260628")
	if wConfigured.Code != http.StatusForbidden || !strings.Contains(wConfigured.Body.String(), "future_agi_credits_off") {
		t.Fatalf("configured video model with credits off: status=%d body=%s, want 403 future_agi_credits_off", wConfigured.Code, wConfigured.Body.String())
	}

	// 2. Opted-in org with DenyModels blocking byteplus/* must be refused 403 managed_model_not_allowed with 0 hold!
	gDeny := setupVideoGateway(t, &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, DenyModels: []string{"byteplus/*"}},
	})
	wDeny := postVideo(gDeny, "vid-deny-1", "byteplus/dreamina-seedance-2-5-260628")
	if wDeny.Code != http.StatusForbidden || !strings.Contains(wDeny.Body.String(), "managed_model_not_allowed") {
		t.Fatalf("DenyModels managed video: status=%d body=%s, want 403 managed_model_not_allowed", wDeny.Code, wDeny.Body.String())
	}
	if acct := gDeny.account(t, "org-m"); acct.HeldMicros != 0 || acct.SpentMicros != 0 {
		t.Fatalf("denied managed video leaked hold/spend: %+v", acct)
	}

	// 3. Opted-in org with MaxCallCostUSD below estimated video cost must be refused 403 with 0 hold!
	tinyCap := 0.0001
	gCap := setupVideoGateway(t, &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, MaxCallCostUSD: &tinyCap},
	})
	wCap := postVideo(gCap, "vid-cap-1", "byteplus/dreamina-seedance-2-5-260628")
	if wCap.Code != http.StatusForbidden {
		t.Fatalf("MaxCallCostUSD managed video: status=%d body=%s, want 403", wCap.Code, wCap.Body.String())
	}
	if acct := gCap.account(t, "org-m"); acct.HeldMicros != 0 || acct.SpentMicros != 0 {
		t.Fatalf("capped managed video leaked hold/spend: %+v", acct)
	}
}

func TestBYOKResponsesPreservesCallerProviderOptions(t *testing.T) {
	byokUp := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"resp_byok_opts","object":"response","status":"completed","model":"gpt-5","output":[],"usage":{"input_tokens":10,"output_tokens":5,"total_tokens":15}}`))
	})
	managedUp := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
	})
	orgCfg := managedOptIn()
	orgCfg.Providers = map[string]*tenant.ProviderConfig{
		"openai": {Enabled: true, APIKey: "sk-org-byok-opts", APIFormat: "openai", Models: []string{"gpt-5"}},
	}
	off := false
	g := newModalitiesTestGateway(t, orgCfg, managedUp, "vercel", "openai", catalog.SourceVercel, map[string]*catalog.Model{}, func(cfg *config.Config) {
		cfg.Providers["openai"] = config.ProviderConfig{
			BaseURL: byokUp.server.URL, APIKey: "fagi-global-openai", APIFormat: "openai",
			Models: []string{"gpt-5"}, AutoDiscover: &off,
		}
	})
	g.ledger.SetMicros("org-m", auth.USDToMicros(5))

	req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(`{"model":"openai/gpt-5","input":"keep my opts","providerOptions":{"gateway":{"order":["openai"]}}}`))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("BYOK responses with providerOptions: status=%d body=%s", w.Code, w.Body.String())
	}
	gotBody, _ := byokUp.body.Load().(string)
	if !strings.Contains(gotBody, `"providerOptions"`) || !strings.Contains(gotBody, `"order":["openai"]`) {
		t.Fatalf("BYOK /v1/responses stripped caller providerOptions! sent body = %s", gotBody)
	}
	if g.account(t, "org-m").SpentMicros != 0 {
		t.Fatalf("BYOK call spent managed credits: %+v", g.account(t, "org-m"))
	}
}

func TestManagedFailoverEnforcesManagedPolicyAndUpdatesBillingPriceCard(t *testing.T) {
	t.Run("failover_target_denied_by_managed_policy_is_skipped", func(t *testing.T) {
		vercelUp := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(`{"error":{"message":"overloaded","type":"server_error"}}`))
		})
		deniedUp := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"resp_should_not_run","object":"response","status":"completed","model":"anthropic/claude-denied","output":[],"usage":{"input_tokens":100,"output_tokens":50,"total_tokens":150}}`))
		})

		orgCfg := &tenant.OrgConfig{
			ManagedModels: &tenant.ManagedModelsConfig{
				Enabled:             true,
				AllowDataCollection: true,
				DenyVendors:         []string{"anthropic"},
			},
			Routing: &tenant.RoutingConfig{FallbackEnabled: true},
		}
		off := false
		g := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{
			configure: func(cfg *config.Config) {
				cfg.Routing.DefaultStrategy = "weighted"
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
					"x-ai/grok-resp": {
						{Provider: "vercel", Weight: 1000000},
						{Provider: "managed-alt", ModelOverride: "anthropic/claude-denied", Weight: 1},
					},
				}
				cfg.Routing.Failover.Enabled = true
				cfg.Routing.Failover.MaxAttempts = 2
				cfg.Providers["vercel"] = config.ProviderConfig{
					BaseURL: vercelUp.server.URL, APIKey: "fagi-v-key", APIFormat: "openai",
					Type: catalog.SourceVercel, Managed: true,
					Models: []string{"x-ai/grok-resp"}, AutoDiscover: &off,
				}
				cfg.Providers["managed-alt"] = config.ProviderConfig{
					BaseURL: deniedUp.server.URL, APIKey: "fagi-alt-key", APIFormat: "openai",
					Type: catalog.SourcePriceCard, Managed: true,
					Models: []string{"anthropic/claude-denied"}, AutoDiscover: &off,
				}
			},
		})
		g.srv.handlers.catalog.Put(&catalog.Snapshot{
			ProviderID: "vercel", Source: catalog.OriginPriceCard, CatalogSource: catalog.SourceVercel, FetchedAt: time.Now(),
			Models: map[string]*catalog.Model{
				"x-ai/grok-resp": {
					ID: "x-ai/grok-resp", Mode: modeldb.ModeChat,
					Prices:    catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
					Endpoints: []catalog.Endpoint{{Source: catalog.SourceVercel, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6}}},
				},
			},
		})
		g.srv.handlers.catalog.Put(&catalog.Snapshot{
			ProviderID: "managed-alt", Source: catalog.OriginPriceCard, CatalogSource: catalog.SourcePriceCard, FetchedAt: time.Now(),
			Models: map[string]*catalog.Model{
				"anthropic/claude-denied": {
					ID: "anthropic/claude-denied", Mode: modeldb.ModeChat,
					Prices:    catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
					Endpoints: []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6}}},
				},
			},
		})
		g.srv.RefreshModelDB()
		g.ledger.SetMicros("org-m", auth.USDToMicros(5))
		deniedCallsBefore := deniedUp.calls.Load()

		req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(`{"model":"x-ai/grok-resp","input":"policy check","max_output_tokens":100}`))
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code == http.StatusOK {
			t.Fatalf("denied failover target should NOT succeed! status=%d body=%s", w.Code, w.Body.String())
		}
		if deniedUp.calls.Load() != deniedCallsBefore {
			t.Fatalf("denied failover target was called %d times, want 0", deniedUp.calls.Load()-deniedCallsBefore)
		}
		if acct := g.account(t, "org-m"); acct.HeldMicros != 0 || acct.SpentMicros != 0 {
			t.Fatalf("failed/denied failover leaked hold/spend: %+v", acct)
		}
	})

	t.Run("failover_updates_billing_price_card_to_provider_B", func(t *testing.T) {
		vercelUp := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(`{"error":{"message":"overloaded","type":"server_error"}}`))
		})
		expensiveUp := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"resp_b","object":"response","status":"completed","model":"x-ai/grok-resp","output":[],"usage":{"input_tokens":1000,"output_tokens":500,"total_tokens":1500}}`))
		})

		orgCfg := &tenant.OrgConfig{
			ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: false},
			Routing:       &tenant.RoutingConfig{FallbackEnabled: true},
		}
		off := false
		g := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{
			configure: func(cfg *config.Config) {
				cfg.Routing.DefaultStrategy = "weighted"
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
					"x-ai/grok-resp": {
						{Provider: "vercel", Weight: 1000000},
						{Provider: "managed-alt", Weight: 1},
					},
				}
				cfg.Routing.Failover.Enabled = true
				cfg.Routing.Failover.MaxAttempts = 2
				cfg.Providers["vercel"] = config.ProviderConfig{
					BaseURL: vercelUp.server.URL, APIKey: "fagi-v-key", APIFormat: "openai",
					Type: catalog.SourceVercel, Managed: true,
					Models: []string{"x-ai/grok-resp"}, AutoDiscover: &off,
				}
				cfg.Providers["managed-alt"] = config.ProviderConfig{
					BaseURL: expensiveUp.server.URL, APIKey: "fagi-alt-key", APIFormat: "openai",
					Type: catalog.SourcePriceCard, Managed: true,
					Models: []string{"x-ai/grok-resp"}, AutoDiscover: &off,
				}
			},
		})
		// Provider A (vercel): $1/M in, $2/M out -> 2000 micros + 5% = 2100 micros.
		g.srv.handlers.catalog.Put(&catalog.Snapshot{
			ProviderID: "vercel", Source: catalog.OriginPriceCard, CatalogSource: catalog.SourceVercel, FetchedAt: time.Now(),
			Models: map[string]*catalog.Model{
				"x-ai/grok-resp": {
					ID: "x-ai/grok-resp", Mode: modeldb.ModeChat,
					Prices:    catalog.Prices{Prompt: 1e-6, Completion: 2e-6},
					Endpoints: []catalog.Endpoint{{ID: "ep-a", Source: catalog.SourceVercel, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 1e-6, Completion: 2e-6}}},
				},
			},
		})
		// Provider B (managed-alt): $10/M in, $20/M out -> 20000 micros + 5% = 21000 micros.
		g.srv.handlers.catalog.Put(&catalog.Snapshot{
			ProviderID: "managed-alt", Source: catalog.OriginPriceCard, CatalogSource: catalog.SourcePriceCard, FetchedAt: time.Now(),
			Models: map[string]*catalog.Model{
				"x-ai/grok-resp": {
					ID: "x-ai/grok-resp", Mode: modeldb.ModeChat,
					Prices:    catalog.Prices{Prompt: 10e-6, Completion: 20e-6},
					Endpoints: []catalog.Endpoint{{ID: "ep-b", Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 10e-6, Completion: 20e-6}}},
				},
			},
		})
		g.srv.RefreshModelDB()
		g.ledger.SetMicros("org-m", auth.USDToMicros(5))

		req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(`{"model":"x-ai/grok-resp","input":"price card failover","max_output_tokens":500}`))
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("failover to provider B failed: status=%d body=%s", w.Code, w.Body.String())
		}
		acct := g.account(t, "org-m")
		// Must settle provider B's price card (21000 micros), NOT provider A's stale card (2100 micros)!
		if acct.HeldMicros != 0 || acct.SpentMicros != 21000 {
			t.Fatalf("failover settled stale price card: acct=%+v, want Held=0 Spent=21000 (provider B)", acct)
		}
		if ob := g.outbox("org-m"); len(ob) != 1 || ob[0]["endpoint_id"] != "ep-b" {
			t.Fatalf("failover outbox did not update endpoint_id to provider B: %+v", ob)
		}
	})
}
