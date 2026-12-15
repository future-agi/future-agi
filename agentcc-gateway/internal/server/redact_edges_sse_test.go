package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// The forms a credential takes in a URL an upstream quotes back in its error
// text, as internal/models/redact_test.go has them. Every value is synthetic.
var reSSECredentialURLs = []struct {
	name, url string
}{
	{"query key", "https://provider.invalid/v1beta/models/m:streamGenerateContent?alt=sse&key=SYNTHKEYvalue0001"},
	{"query sig", "https://provider.invalid/blob/c?sv=2024-11-04&sig=SYNTHSIGvalue0002"},
	{"query api_key", "https://provider.invalid/v1/chat?api_key=SYNTHAPIKEYvalue0003"},
	{"query access_token", "https://provider.invalid/v1/files?access_token=SYNTHACCESSvalue0004"},
	{"userinfo user and password", "https://svc-account:SYNTHPASSvalue0005@provider.invalid/v1/messages"},
	{"userinfo token only", "https://SYNTHUSERTOKENvalue0006@provider.invalid/v1/messages"},
	{"query with a bad escape", "https://provider.invalid/v1/x?key=SYNTHBADESCvalue0007&q=%zz"},
}

// reSSEControlMessage is an upstream error with no credential in it: it must
// reach the client exactly as the upstream wrote it.
const reSSEControlMessage = "upstream overloaded, retry later (https://provider.invalid/v1/messages): permission denied"

// reSSECredentialMessage is the upstream's error text carrying url.
func reSSECredentialMessage(url string) string {
	return "upstream rejected the call to " + url + ": permission denied"
}

// reSSEUpstream answers the gateway's streaming call in Anthropic or Gemini
// format: one event of output, so the stream has started, then the
// provider's own mid-stream error event carrying message.
func reSSEUpstream(t *testing.T, message string) *httptest.Server {
	t.Helper()
	quoted, err := json.Marshal(message)
	if err != nil {
		t.Fatal(err)
	}
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		if r.Method != http.MethodPost { // the server lists models at start
			io.WriteString(w, `{"data":[],"models":[]}`)
			return
		}
		var head, failure string
		switch {
		case strings.HasSuffix(r.URL.Path, "/messages"):
			head = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n" +
				"event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n" +
				"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"hello there\"}}\n\n"
			failure = "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"permission_error\",\"message\":" + string(quoted) + "}}\n\n"
		case strings.HasSuffix(r.URL.Path, ":streamGenerateContent"):
			head = "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hello there\"}]}}],\"modelVersion\":\"gemini-3.7-flash\"}\n\n"
			failure = "data: {\"error\":{\"code\":403,\"message\":" + string(quoted) + ",\"status\":\"PERMISSION_DENIED\"}}\n\n"
		default:
			http.Error(w, "unexpected path "+r.URL.Path, http.StatusNotFound)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, head)
		w.(http.Flusher).Flush()
		// The adapter's error channel can win a select against output it has
		// queued; a pause lets the output go first, as it does on the wire.
		time.Sleep(50 * time.Millisecond)
		io.WriteString(w, failure)
		w.(http.Flusher).Flush()
	}))
	t.Cleanup(ts.Close)
	return ts
}

// reSSEResult is what a client got on one streamed request.
type reSSEResult struct {
	status      int
	contentType string
	body        string
	frames      []string // each event's text, its terminating blank line removed
	errFrame    string   // the last event, the error
	errType     string
	errCode     string
	errMessage  string
}

// reSSEStream streams route through a real gateway whose providers point at
// an upstream that fails mid-stream with message.
func reSSEStream(t *testing.T, route streamRoute, message string) reSSEResult {
	t.Helper()
	upstream := reSSEUpstream(t, message)
	gateway := streamingGateway(t, upstream.URL)
	resp, body := postStream(t, gateway, route, nil)
	res := reSSEResult{status: resp.StatusCode, contentType: resp.Header.Get("Content-Type"), body: body}
	if !strings.HasSuffix(body, "\n\n") {
		t.Fatalf("the stream does not end with a complete event:\n%q", body)
	}
	res.frames = strings.Split(strings.TrimSuffix(body, "\n\n"), "\n\n")
	res.errFrame = res.frames[len(res.frames)-1]
	data, ok := strings.CutPrefix(res.errFrame, "data: ")
	if !ok || strings.Contains(data, "\n") {
		t.Fatalf("the last event is not one data: line:\n%q\nbody:\n%s", res.errFrame, body)
	}
	var envelope struct {
		Error struct {
			Message string `json:"message"`
			Type    string `json:"type"`
			Code    string `json:"code"`
		} `json:"error"`
	}
	if err := json.Unmarshal([]byte(data), &envelope); err != nil {
		t.Fatalf("the last event is not an error object: %v\n%q", err, data)
	}
	res.errType, res.errCode, res.errMessage = envelope.Error.Type, envelope.Error.Code, envelope.Error.Message
	if res.errType == "" || res.errCode == "" {
		t.Fatalf("the error event has no type or code: %s", data)
	}
	return res
}

// An upstream's mid-stream error event that quotes a URL with a credential in
// it must reach the client of /v1/chat/completions and /v1/completions with
// the credential gone and nothing else changed: the diagnostic text, the
// error's type and code, the status and the SSE framing are those of the same
// error with no credential in it.
func TestRedactEdgesSSEStreamErrorEvent(t *testing.T) {
	for _, provider := range []struct{ name, model string }{
		{"anthropic", "claude-sonnet-5-5"},
		{"gemini", "gemini-3.7-flash"},
	} {
		routes := []streamRoute{
			{"chat completions", "/v1/chat/completions", `{"model":"` + provider.model + `","stream":true,"messages":[{"role":"user","content":"hi"}]}`},
			{"text completions", "/v1/completions", `{"model":"` + provider.model + `","prompt":"hi","stream":true}`},
		}
		for _, route := range routes {
			t.Run(provider.name+"/"+route.name, func(t *testing.T) {
				control := reSSEStream(t, route, reSSEControlMessage)

				t.Run("control relayed unchanged", func(t *testing.T) {
					if control.status != http.StatusOK || !strings.HasPrefix(control.contentType, "text/event-stream") {
						t.Errorf("status %d %q, want 200 text/event-stream", control.status, control.contentType)
					}
					if control.errMessage != reSSEControlMessage {
						t.Errorf("error message changed:\n  got  %q\n  want %q", control.errMessage, reSSEControlMessage)
					}
					if strings.Contains(control.body, "data: [DONE]") {
						t.Errorf("a failed stream sent [DONE]:\n%s", control.body)
					}
				})

				for _, cred := range reSSECredentialURLs {
					t.Run(cred.name, func(t *testing.T) {
						got := reSSEStream(t, route, reSSECredentialMessage(cred.url))
						if strings.Contains(got.body, "SYNTH") {
							t.Errorf("the credential reached the client:\n%s", got.errFrame)
						}
						for _, keep := range []string{"permission denied", "provider.invalid", "upstream rejected the call to"} {
							if !strings.Contains(got.errMessage, keep) {
								t.Errorf("the diagnostic %q was lost: %q", keep, got.errMessage)
							}
						}
						if got.status != control.status || got.contentType != control.contentType {
							t.Errorf("status %d %q, want the control's %d %q", got.status, got.contentType, control.status, control.contentType)
						}
						if got.errType != control.errType || got.errCode != control.errCode {
							t.Errorf("error type/code = %q/%q, want the control's %q/%q", got.errType, got.errCode, control.errType, control.errCode)
						}
						if !reSSESameFraming(got.frames, control.frames) {
							t.Errorf("framing differs from the control's:\n  got  %v\n  want %v", reSSEFrameShapes(got.frames), reSSEFrameShapes(control.frames))
						}
						if strings.Contains(got.body, "data: [DONE]") {
							t.Errorf("a failed stream sent [DONE]:\n%s", got.body)
						}
					})
				}
			})
		}
	}
}

// reSSESameFraming: got's error event is framed as the control's, and every
// event before it is framed as one of the control's events are. The number of
// output events before the error is not compared: it is the upstream's timing.
func reSSESameFraming(got, control []string) bool {
	gotShapes, controlShapes := reSSEFrameShapes(got), reSSEFrameShapes(control)
	if gotShapes[len(gotShapes)-1] != controlShapes[len(controlShapes)-1] {
		return false
	}
	known := map[string]bool{}
	for _, shape := range controlShapes {
		known[shape] = true
	}
	for _, shape := range gotShapes {
		if !known[shape] {
			return false
		}
	}
	return true
}

// reSSEFrameShapes names each event by its field names ("event:", "data:"),
// so two streams' framing compares without their payloads.
func reSSEFrameShapes(frames []string) []string {
	shapes := make([]string, len(frames))
	for i, frame := range frames {
		var fields []string
		for _, line := range strings.Split(frame, "\n") {
			name, _, _ := strings.Cut(line, ":")
			fields = append(fields, name+":")
		}
		shapes[i] = strings.Join(fields, "")
	}
	return shapes
}
