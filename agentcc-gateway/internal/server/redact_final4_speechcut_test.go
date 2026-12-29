package server

// gorilla/websocket keeps only the first 1024 bytes of a refused handshake's
// body, so the body speechDialError reads can be cut inside a URL: inside its
// password, before the "@" that marks it as one, or inside a JSON-escaped
// query. The front of the credential must not reach the client; every byte
// before the cut URL, the status, the type and the code stay as they were.

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/gorilla/websocket"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const sc4Cap = 1024

// sc4CutBody pads head so the body's first sc4Cap bytes end just after the
// first keep bytes of tail, and returns the whole body (longer than the cap)
// and the text before tail's URL.
func sc4CutBody(head, tail string, keep int) (string, string) {
	pad := sc4Cap - len(head) - keep
	prefix := head + strings.Repeat("p", pad-1) + " "
	return prefix + tail, prefix
}

// sc4Case is a refusal body cut by gorilla inside a credential URL; secret is
// the front of the credential that must not survive.
type sc4Case struct{ name, body, prefix, secret string }

func sc4Cases() []sc4Case {
	userinfo := "wss://svc:SYNTHPWspeechcut0401abcdefghij@provider.invalid/v1/listen?model=nova-3 refused"
	query := "wss://provider.invalid/v1/listen?model=nova-3&key=SYNTHKEYspeechcut0402abcdefghij refused"
	escQuery := `wss:\/\/provider.invalid\/v1\/listen?model=nova-3&key=SYNTHKEYspeechcut0403abcdefghij refused"}`
	escUser := `wss:\/\/svc:SYNTHPWspeechcut0404abcdefghij@provider.invalid\/v1\/listen refused"}`
	const jsonHead = `{"err_code":"INVALID_AUTH","err_msg":"`
	var out []sc4Case
	add := func(name, head, tail string, keep int, secret string) {
		body, prefix := sc4CutBody(head, tail, keep)
		out = append(out, sc4Case{name, body, prefix, secret})
	}
	add("plain_mid_password", "refused: ", userinfo, len("wss://svc:SYNTHPWspeech"), "SYNTH")
	add("plain_mid_password_comma", "refused: ", "wss://svc:SYNTHPW,speechcut0405@provider.invalid/v1", len("wss://svc:SYNTHPW,spe"), "SYNTH")
	add("plain_mid_query", "refused: ", query, len("wss://provider.invalid/v1/listen?model=nova-3&key=SYNTHKEYspe"), "SYNTH")
	add("json_mid_password", jsonHead, escUser, len(`wss:\/\/svc:SYNTHPWspeech`), "SYNTH")
	add("json_mid_query", jsonHead, escQuery, len(`wss:\/\/provider.invalid\/v1\/listen?model=nova-3&key=SYNTHKEYspe`), "SYNTH")
	// Cuts that leave a userinfo that reads as a host, or a password that
	// still reads as a host and a port.
	add("plain_mid_token_userinfo", "refused: ", "wss://SYNTHTOKspeechcut0407abcdefghij@provider.invalid/v1 refused", len("wss://SYNTHTOKspeech"), "SYNTH")
	add("plain_mid_password_with_colon", "refused: ", "wss://svc:SYNTHPW:speechcut0408@provider.invalid/v1 refused", len("wss://svc:SYNTHPW:spe"), "SYNTH")
	add("plain_mid_numeric_password", "refused: ", "wss://svc:4815162342108@provider.invalid/v1 refused", len("wss://svc:48151623"), "48151623")
	add("json_mid_token_userinfo", jsonHead, `wss:\/\/SYNTHTOKspeechcut0409abcdefghij@provider.invalid\/v1 refused"}`, len(`wss:\/\/SYNTHTOKspeech`), "SYNTH")
	add("json_mid_numeric_password", jsonHead, `wss:\/\/svc:4815162342108@provider.invalid\/v1 refused"}`, len(`wss:\/\/svc:48151623`), "48151623")
	add("json_mid_partial_escape", jsonHead, `wss:\/\/svc:SYNTHPWspeechcut0406\u0040provider.invalid refused"}`, len(`wss:\/\/svc:SYNTHPWspeechcut0406\u00`), "SYNTH")
	return out
}

func sc4Message(t *testing.T, raw string) models.ErrorDetail {
	t.Helper()
	var resp models.ErrorResponse
	if err := json.Unmarshal([]byte(raw), &resp); err != nil {
		t.Fatalf("not an error body: %v: %s", err, raw)
	}
	return resp.Error
}

func TestRedactFinal4SpeechcutRefusalCutByTheDialer(t *testing.T) {
	var refusal atomic.Value
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !websocket.IsWebSocketUpgrade(r) {
			http.NotFound(w, r)
			return
		}
		w.WriteHeader(http.StatusBadRequest)
		io.WriteString(w, refusal.Load().(string))
	}))
	t.Cleanup(upstream.Close)
	base := newRFSGateway(t, upstream.URL)

	for _, c := range sc4Cases() {
		t.Run(c.name, func(t *testing.T) {
			refusal.Store(c.body)
			status, got := sc4Dial(t, base)
			if status != http.StatusBadRequest {
				t.Fatalf("status %d, want the vendor's 400: %s", status, got)
			}
			if strings.Contains(got, c.secret) {
				t.Errorf("the front of the credential reached the client:\n...%s", got[len(got)-120:])
			}
			e := sc4Message(t, got)
			if e.Type != models.ErrTypeUpstream || e.Code != "provider_400" {
				t.Errorf("type/code = %s/%s, want %s/provider_400", e.Type, e.Code, models.ErrTypeUpstream)
			}
			if !strings.HasPrefix(e.Message, c.prefix) {
				t.Errorf("the text before the cut URL changed:\n got: %.120s...", e.Message)
			}
		})
	}

	// Controls: a short body ending with a complete URL, and a cut body whose
	// URL ended before the cut, are relayed as they were.
	controls := map[string]string{
		"short_url_at_end": "upstream overloaded, see https://provider.invalid/v1/status?model=nova-3",
		"cut_after_url":    "see https://provider.invalid/docs?topic=encoding then " + strings.Repeat("q", 2000),
		"cut_json":         `{"err_msg":"see https:\/\/provider.invalid\/docs?topic=encoding&lang=en","detail":"` + strings.Repeat("q", 2000),
	}
	for name, body := range controls {
		t.Run("control/"+name, func(t *testing.T) {
			refusal.Store(body)
			status, got := sc4Dial(t, base)
			if status != http.StatusBadRequest {
				t.Fatalf("status %d, want the vendor's 400: %s", status, got)
			}
			kept := body
			if len(kept) > sc4Cap {
				kept = kept[:sc4Cap]
			}
			if want := rfsErrorBody("provider_400", strings.TrimSpace(kept)); got != want {
				t.Errorf("control changed:\n got: %s\nwant: %s", got, want)
			}
		})
	}
}

// speechDialError given a 1024-byte body, as gorilla hands it over.
func TestRedactFinal4SpeechcutDialErrorOnACappedBody(t *testing.T) {
	for _, c := range sc4Cases() {
		t.Run(c.name, func(t *testing.T) {
			body := c.body[:sc4Cap]
			resp := &http.Response{StatusCode: http.StatusBadRequest, Status: "400 Bad Request", Body: io.NopCloser(strings.NewReader(body))}
			apiErr, ok := speechDialError(resp, nil).(*models.APIError)
			if !ok {
				t.Fatalf("speechDialError did not return an APIError")
			}
			if strings.Contains(apiErr.Message, c.secret) {
				t.Errorf("the front of the credential survived: ...%s", apiErr.Message[len(apiErr.Message)-80:])
			}
			if !strings.HasPrefix(apiErr.Message, c.prefix) {
				t.Errorf("the text before the cut URL changed: %.120s...", apiErr.Message)
			}
			if apiErr.Status != http.StatusBadRequest || apiErr.Code != "provider_400" || apiErr.Type != models.ErrTypeUpstream {
				t.Errorf("status/type/code = %d/%s/%s", apiErr.Status, apiErr.Type, apiErr.Code)
			}
		})
	}
	// Control: an uncut body ending with a complete URL stays as it is.
	ctl := "upstream overloaded, see https://provider.invalid/v1/status?model=nova-3"
	resp := &http.Response{StatusCode: http.StatusBadRequest, Status: "400 Bad Request", Body: io.NopCloser(strings.NewReader(ctl))}
	if got := speechDialError(resp, nil).(*models.APIError).Message; got != ctl {
		t.Errorf("control changed: %s", got)
	}
}

// sc4Dial asks the gateway for rfsListen as a WebSocket handshake and returns
// the refusal's status and its whole body (gorilla's own client would cut it
// to 1024 bytes).
func sc4Dial(t *testing.T, base string) (int, string) {
	t.Helper()
	req, err := http.NewRequest(http.MethodGet, "http"+strings.TrimPrefix(base, "ws")+rfsListen, nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Connection", "Upgrade")
	req.Header.Set("Upgrade", "websocket")
	req.Header.Set("Sec-WebSocket-Version", "13")
	req.Header.Set("Sec-WebSocket-Key", "dGhlIHNhbXBsZSBub25jZQ==")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("no handshake response: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusSwitchingProtocols {
		t.Fatalf("the session opened, want a refusal")
	}
	raw, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(raw)
}
