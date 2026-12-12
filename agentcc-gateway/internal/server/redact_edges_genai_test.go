package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// The native GenAI passthrough stream (streamGenerateContent, alt=sse, a
// Gemini-format provider) relays an error chunk the upstream sends in its
// own stream. When that chunk's message names a URL carrying a credential,
// the client must not get the credential, while the diagnosis (the host, the
// reason) and the chunk's shape (framing, code, status) stay as they are for
// the same error without one. The credentials are synthetic.

// reGenaiErrorEvent is the upstream's error chunk carrying message.
func reGenaiErrorEvent(message string) string {
	return `data: {"error":{"code":403,"message":"` + message + `","status":"PERMISSION_DENIED"}}` + "\n\n"
}

// reGenaiUpstream serves the native GenAI stream: one chunk of answer, then
// errorEvent, then the end of the body.
func reGenaiUpstream(t *testing.T, errorEvent string) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, ":streamGenerateContent") {
			io.WriteString(w, `{"data":[]}`) // the startup connectivity check
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, b3GenAIUpstreamFor(b3GenAINativeRoute).head)
		w.(http.Flusher).Flush()
		io.WriteString(w, errorEvent)
		w.(http.Flusher).Flush()
	}))
	t.Cleanup(ts.Close)
	return ts
}

// reGenaiRelayed is what the client and the request log got for one upstream
// error chunk.
type reGenaiRelayed struct {
	status      int
	contentType string
	body        string
	recorded    int32
}

func reGenaiRelay(t *testing.T, errorEvent string) reGenaiRelayed {
	t.Helper()
	capture := &b3GenAICapturePlugin{}
	upstream := reGenaiUpstream(t, errorEvent)
	gateway := b3GenAIGateway(t, upstream.URL, capture)
	resp, body := b3GenAIPost(t, gateway, b3GenAINativeRoute, nil)
	return reGenaiRelayed{
		status:      resp.StatusCode,
		contentType: resp.Header.Get("Content-Type"),
		body:        body,
		recorded:    capture.status.Load(),
	}
}

// reGenaiStreamShape is the shape of a relayed stream that ends in an error
// chunk: everything but the error's message.
type reGenaiStreamShape struct {
	status      int
	contentType string
	recorded    int32
	events      []string // event name of every frame
	head        string   // data of the first frame
	errCode     float64
	errStatus   string
	errKeys     string
}

func reGenaiShape(t *testing.T, got reGenaiRelayed) (reGenaiStreamShape, string) {
	t.Helper()
	frames := b3GenAIFrames(got.body)
	if len(frames) != 2 {
		t.Fatalf("relayed %d frames, want the answer chunk then the error chunk:\n%s", len(frames), got.body)
	}
	shape := reGenaiStreamShape{
		status: got.status, contentType: got.contentType, recorded: got.recorded,
		head: frames[0].data,
	}
	for _, f := range frames {
		shape.events = append(shape.events, f.event)
	}
	var payload map[string]map[string]any
	if err := json.Unmarshal([]byte(frames[1].data), &payload); err != nil {
		t.Fatalf("error chunk is not JSON: %v\n%s", err, got.body)
	}
	errObj, ok := payload["error"]
	if !ok || len(payload) != 1 {
		t.Fatalf("error chunk is not {\"error\":{...}}:\n%s", got.body)
	}
	shape.errCode, _ = errObj["code"].(float64)
	shape.errStatus, _ = errObj["status"].(string)
	var keys []string
	for _, k := range []string{"code", "message", "status"} {
		if _, ok := errObj[k]; ok {
			keys = append(keys, k)
		}
	}
	shape.errKeys = strings.Join(keys, ",")
	if len(errObj) != len(keys) {
		t.Errorf("error chunk has fields beyond code, message and status:\n%s", got.body)
	}
	message, _ := errObj["message"].(string)
	return shape, message
}

func reGenaiSameShape(a, b reGenaiStreamShape) bool {
	if a.status != b.status || a.contentType != b.contentType || a.recorded != b.recorded ||
		a.head != b.head || a.errCode != b.errCode || a.errStatus != b.errStatus ||
		a.errKeys != b.errKeys || len(a.events) != len(b.events) {
		return false
	}
	for i := range a.events {
		if a.events[i] != b.events[i] {
			return false
		}
	}
	return true
}

const reGenaiControlMessage = "upstream overloaded, retry later: https://provider.invalid/v1/messages: permission denied"

func TestRedactEdgesGenAIStreamErrorRelay(t *testing.T) {
	// The same error without a credential: relayed byte for byte, and the
	// shape every credential case must keep.
	controlEvent := reGenaiErrorEvent(reGenaiControlMessage)
	var control reGenaiStreamShape
	t.Run("control/no-credential", func(t *testing.T) {
		got := reGenaiRelay(t, controlEvent)
		want := b3GenAIUpstreamFor(b3GenAINativeRoute).head + controlEvent
		if got.body != want {
			t.Fatalf("control stream not relayed as sent:\n got %q\nwant %q", got.body, want)
		}
		var message string
		control, message = reGenaiShape(t, got)
		if message != reGenaiControlMessage {
			t.Errorf("control message = %q, want %q", message, reGenaiControlMessage)
		}
		if control.status != http.StatusOK || !strings.HasPrefix(control.contentType, "text/event-stream") {
			t.Errorf("control: status %d content-type %q, want a 200 event stream", control.status, control.contentType)
		}
		if control.errCode != 403 || control.errStatus != "PERMISSION_DENIED" {
			t.Errorf("control: code %v status %q, want 403 PERMISSION_DENIED", control.errCode, control.errStatus)
		}
	})
	if control.errStatus == "" {
		t.Fatal("control case did not establish the stream's shape")
	}

	for _, tc := range []struct {
		name, url string
	}{
		{"key", "https://provider.invalid/v1beta/models/m:streamGenerateContent?alt=sse&key=SYNTHKEYvalue0001"},
		{"sig", "https://provider.invalid/blob/c?sv=2024-11-04&sig=SYNTHSIGvalue0002"},
		{"api_key", "https://provider.invalid/v1/chat?api_key=SYNTHAPIKEYvalue0003"},
		{"access_token", "https://provider.invalid/v1/files?access_token=SYNTHACCESSvalue0004"},
		{"user-pass", "https://svc-account:SYNTHPASSvalue0005@provider.invalid/v1/messages"},
		{"user-only", "https://SYNTHUSERTOKENvalue0006@provider.invalid/v1/messages"},
		{"bad-percent-escape", "https://provider.invalid/v1/x?key=SYNTHBADESCvalue0007&q=%zz"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			message := "upstream rejected the call to " + tc.url + ": permission denied"
			got := reGenaiRelay(t, reGenaiErrorEvent(message))
			t.Logf("relayed body: %q", got.body)

			if strings.Contains(got.body, "SYNTH") {
				t.Errorf("the relayed stream leaks the credential:\n%s", got.body)
			}
			shape, relayedMessage := reGenaiShape(t, got)
			for _, keep := range []string{"permission denied", "provider.invalid", "upstream rejected the call to"} {
				if !strings.Contains(relayedMessage, keep) {
					t.Errorf("relayed message lost %q, which is diagnostic, not secret: %q", keep, relayedMessage)
				}
			}
			if !reGenaiSameShape(shape, control) {
				t.Errorf("stream shape differs from the same error without a credential:\n got %+v\nwant %+v", shape, control)
			}
		})
	}
}
