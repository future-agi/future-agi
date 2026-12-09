package server

// A speech relay (GET /deepgram/v1/listen and the other vendor WebSocket
// routes) reports a vendor that refuses the handshake with the vendor's own
// response body, and a vendor it cannot reach with the dial error. Either can
// carry the URL the vendor was called with, key and all: a vendor's JSON
// error body echoes it with its slashes escaped ("wss:\/\/...") or its '&'
// written as \u0026, which a reader of the gateway's error decodes back. That
// credential must not reach the client. Only the credential changes: the
// status, the error's type and code, and every other byte of the vendor's
// text stay as the vendor sent them (streaming.RedactEvent, which redacts each
// JSON string as the text it decodes to), and a body without a credential is
// relayed byte for byte, as before.

import (
	"bytes"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/gorilla/websocket"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

const rfsListen = "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000"

// rfsCredentialURLs are the synthetic credential forms a vendor's URL can
// carry.
var rfsCredentialURLs = []struct{ name, url string }{
	{"key", "wss://provider.invalid/v1/listen?model=nova-3&key=SYNTHKEYvalue0101"},
	{"sig", "wss://provider.invalid/v1/listen?sv=2024-11-04&sig=SYNTHSIGvalue0102"},
	{"api_key", "wss://provider.invalid/v1/listen?model=nova-3&api_key=SYNTHAPIKEYvalue0103"},
	{"access_token", "wss://provider.invalid/v1/listen?model=nova-3&access_token=SYNTHACCESSvalue0104"},
	{"user_pass", "wss://svc-account:SYNTHPASSvalue0105@provider.invalid/v1/listen?model=nova-3"},
	{"user_only", "wss://SYNTHUSERTOKENvalue0106@provider.invalid/v1/listen?model=nova-3"},
	{"bad_percent_escape", "wss://provider.invalid/v1/listen?model=nova-3&key=SYNTHBADESCvalue0107&q=%zz"},
}

// rfsBodies are the shapes in which a vendor's handshake refusal can carry
// message: plain text, JSON as Go writes it (HTML escaping on, so '&' is
// \u0026), and JSON with its slashes escaped.
func rfsBodies(message string) map[string]string {
	plain := "upstream rejected the call to " + message + ": permission denied"
	var buf bytes.Buffer
	_ = json.NewEncoder(&buf).Encode(map[string]string{
		"err_code": "INVALID_AUTH", "err_msg": plain, "request_id": "req-rfs-0001",
	})
	goJSON := strings.TrimRight(buf.String(), "\n")
	escaped := `{"err_code":"INVALID_AUTH","err_msg":"` +
		strings.ReplaceAll(plain, "/", `\/`) + `","request_id":"req-rfs-0001"}`
	return map[string]string{"plain": plain, "go_json": goJSON, "escaped_slash_json": escaped}
}

// rfsErrorBody is the gateway's error body for an upstream error with
// status-derived code and message, encoded as models.WriteError encodes it.
func rfsErrorBody(code, message string) string {
	var buf bytes.Buffer
	_ = json.NewEncoder(&buf).Encode(models.ErrorResponse{Error: models.ErrorDetail{
		Message: message, Type: models.ErrTypeUpstream, Code: code,
	}})
	return buf.String()
}

// newRFSGateway builds a gateway (auth off) whose Deepgram provider is at
// baseURL, served through the real router.
func newRFSGateway(t *testing.T, baseURL string) string {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = false
	cfg.Providers["deepgram"] = config.ProviderConfig{BaseURL: baseURL, APIKey: "platform-deepgram", APIFormat: "deepgram"}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	gw := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(gw.Close)
	return "ws" + strings.TrimPrefix(gw.URL, "http")
}

// rfsDial opens rfsListen at the gateway and returns the refusal's status and
// body.
func rfsDial(t *testing.T, base string) (int, string) {
	t.Helper()
	conn, resp, err := websocket.DefaultDialer.Dial(base+rfsListen, nil)
	if conn != nil {
		conn.Close()
		t.Fatalf("the session opened, want a refusal")
	}
	if resp == nil {
		t.Fatalf("no handshake response: %v", err)
	}
	raw, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(raw)
}

func TestSpeechRelayHandshakeRefusalCarriesNoURLCredential(t *testing.T) {
	var refusal atomic.Value // the vendor's refusal body
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !websocket.IsWebSocketUpgrade(r) {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		io.WriteString(w, refusal.Load().(string))
	}))
	t.Cleanup(upstream.Close)
	base := newRFSGateway(t, upstream.URL)

	for _, c := range rfsCredentialURLs {
		for shape, body := range rfsBodies(c.url) {
			t.Run(c.name+"/"+shape, func(t *testing.T) {
				refusal.Store(body)
				status, got := rfsDial(t, base)
				if status != http.StatusBadRequest {
					t.Fatalf("status %d, want the vendor's 400: %s", status, got)
				}
				if strings.Contains(got, "SYNTH") {
					t.Errorf("the vendor URL's credential reached the client:\n%s", got)
				}
				redacted := string(streaming.RedactEvent(streaming.Event{Raw: []byte(strings.TrimSpace(body))}).Raw)
				if want := rfsErrorBody("provider_400", redacted); got != want {
					t.Errorf("refusal changed beyond the credential:\n got: %s\nwant: %s", got, want)
				}
				for _, keep := range []string{"upstream rejected the call to", "permission denied", "provider.invalid"} {
					if !strings.Contains(got, keep) {
						t.Errorf("lost %q, which is diagnostic, not secret:\n%s", keep, got)
					}
				}
			})
		}
	}

	// Controls: a refusal without a credential is relayed as base relays it.
	controls := map[string]string{
		"text":           "invalid encoding for this model",
		"url":            "upstream overloaded, retry later (wss://provider.invalid/v1/listen?model=nova-3&encoding=linear16)",
		"go_json":        `{"err_code":"Bad Request","err_msg":"unsupported sample_rate","request_id":"req-rfs-0002"}`,
		"escaped_json":   `{"err_msg":"see https:\/\/provider.invalid\/docs?topic=encoding&lang=en","request_id":"req-rfs-0003"}`,
		"padded_newline": "  model not found\n",
	}
	for name, body := range controls {
		t.Run("control/"+name, func(t *testing.T) {
			refusal.Store(body)
			status, got := rfsDial(t, base)
			if status != http.StatusBadRequest {
				t.Fatalf("status %d, want the vendor's 400: %s", status, got)
			}
			if want := rfsErrorBody("provider_400", strings.TrimSpace(body)); got != want {
				t.Errorf("control changed:\n got: %s\nwant: %s", got, want)
			}
		})
	}
}

func TestSpeechRelayDialFailureCarriesNoURLCredential(t *testing.T) {
	// A loopback port nothing listens on.
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	addr := ln.Addr().String()
	ln.Close()

	bases := []struct{ name, url string }{
		{"key", "http://" + addr + "/?key=SYNTHKEYvalue0201"},
		{"sig", "http://" + addr + "/?sv=2024-11-04&sig=SYNTHSIGvalue0202"},
		{"api_key", "http://" + addr + "/?api_key=SYNTHAPIKEYvalue0203"},
		{"access_token", "http://" + addr + "/?access_token=SYNTHACCESSvalue0204"},
		{"user_pass", "http://svc-account:SYNTHPASSvalue0205@" + addr},
		{"user_only", "http://SYNTHUSERTOKENvalue0206@" + addr},
		{"bad_percent_escape", "http://" + addr + "/?key=SYNTHBADESCvalue0207&q=%zz"},
		{"control", "http://" + addr},
	}
	for _, b := range bases {
		t.Run(b.name, func(t *testing.T) {
			status, got := rfsDial(t, newRFSGateway(t, b.url))
			if status != http.StatusBadGateway {
				t.Fatalf("status %d, want 502: %s", status, got)
			}
			if strings.Contains(got, "SYNTH") {
				t.Errorf("the vendor URL's credential reached the client:\n%s", got)
			}
			var resp models.ErrorResponse
			if err := json.Unmarshal([]byte(got), &resp); err != nil {
				t.Fatalf("not an error body: %v: %s", err, got)
			}
			if resp.Error.Type != models.ErrTypeUpstream || resp.Error.Code != "provider_502" ||
				!strings.HasPrefix(resp.Error.Message, "connecting to the speech provider: ") {
				t.Errorf("error %+v, want upstream_error provider_502 connecting to the speech provider", resp.Error)
			}
			if want := rfsErrorBody("provider_502", resp.Error.Message); got != want {
				t.Errorf("error body shape changed:\n got: %s\nwant: %s", got, want)
			}
		})
	}
}
