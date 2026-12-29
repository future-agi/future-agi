package server

import (
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// rf3Escape is s written inside a JSON string by an encoder that escapes "/"
// as \/ and "&" as \u0026.
func rf3Escape(s string) string {
	r := strings.NewReplacer(`\`, `\\`, `"`, `\"`, `/`, `\/`, `&`, `\u0026`)
	return r.Replace(s)
}

// A "#" in a base_url's password: Go cuts the URL at the "#" before quoting
// it and repeats the password's front as the port it could not read. Neither
// copy reaches the client.
func TestRedactFinal3BaseURLPasswordWithAHash(t *testing.T) {
	calls := []struct{ name, method, path, body string }{
		{"chat", http.MethodPost, "/v1/chat/completions", `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`},
		{"responses", http.MethodPost, "/v1/responses", `{"model":"gpt-4o","input":"hi"}`},
		{"create_run", http.MethodPost, "/v1/threads/thread_rf/runs", `{"assistant_id":"asst_rf"}`},
		{"list_vector_store_files", http.MethodGet, "/v1/vector_stores/vs_rf/files", ""},
	}
	for _, call := range calls {
		// Each case fails the way its control does: Go refuses the URL (a
		// port that is not a number), or the dial fails on the host Go read.
		for _, tc := range []struct{ name, baseURL, controlURL string }{
			{"hash", "https://svc:SYNTHPWhash3001#rest@provider.invalid", "https://provider.invalid:abc"},
			{"hash_first", "https://svc:#SYNTHPWhash3002@provider.invalid", "https://rf3-unreachable.invalid"},
			{"user_only_hash", "https://SYNTHUThash3003#x@provider.invalid", "https://rf3-unreachable.invalid"},
		} {
			t.Run(call.name+"/"+tc.name, func(t *testing.T) {
				control := objCall(t, rfGateway(t, tc.controlURL), call.method, call.path, rfKey, call.body, nil)
				controlErr := rfDecodeError(t, control.Body.String())
				w := objCall(t, rfGateway(t, tc.baseURL), call.method, call.path, rfKey, call.body, nil)
				got := w.Body.String()
				if w.Code != control.Code {
					t.Errorf("status %d, want %d as without a credential: %s", w.Code, control.Code, got)
				}
				for _, secret := range []string{"SYNTH", "hash30", "#rest", "#x"} {
					if strings.Contains(got, secret) {
						t.Errorf("the base_url's credential %q reached the client:\n%s", secret, got)
					}
				}
				e := rfDecodeError(t, got)
				if e.Type != controlErr.Type || e.Code != controlErr.Code {
					t.Errorf("type/code = %s/%s, want %s/%s", e.Type, e.Code, controlErr.Type, controlErr.Code)
				}
			})
		}
	}
}

// An upstream body that is not the OpenAI envelope becomes the message as
// written. A Go error held in it as a JSON string, itself held in another,
// is escaped twice or three times: every level keeps its credential out.
func TestRedactFinal3UpstreamRepeatedlyEscapedURL(t *testing.T) {
	plain := `Post "https://svc:SYNTHPWrep3011@provider.invalid/v1?alt=1&key=SYNTHKEYrep3011&page=2": EOF`
	ctlPlain := `Post "https://provider.invalid/v1?alt=1&page=2": EOF`
	for _, level := range []int{2, 3} {
		in, ctl := plain, ctlPlain
		for l := 0; l < level; l++ {
			in, ctl = rf3Escape(in), rf3Escape(ctl)
		}
		w := rfChatWithUpstreamError(t, `{"detail":"`+in+`"}`)
		control := rfChatWithUpstreamError(t, `{"detail":"`+ctl+`"}`)
		got := w.Body.String()
		if w.Code != control.Code {
			t.Errorf("level %d: status %d, want %d as without a credential: %s", level, w.Code, control.Code, got)
		}
		if strings.Contains(got, "SYNTH") {
			t.Errorf("level %d: the upstream's credential reached the client:\n%s", level, got)
		}
		e, ce := rfDecodeError(t, got), rfDecodeError(t, control.Body.String())
		if e.Type != ce.Type || e.Code != ce.Code {
			t.Errorf("level %d: type/code = %s/%s, want %s/%s", level, e.Type, e.Code, ce.Type, ce.Code)
		}
		if want := models.RedactCredentials(e.Message); e.Message != want {
			t.Errorf("level %d: message is not the body with only its credential removed:\n got: %s\nwant: %s", level, e.Message, want)
		}
	}
}

// A speech vendor's refusal body is read up to a limit; a URL that runs past
// the limit must not leave the front of its credential in what is kept.
func TestRedactFinal3SpeechRefusalCutInsideACredential(t *testing.T) {
	for _, pad := range []int{4060, 4070, 4080, 4090} {
		body := strings.Repeat("p", pad) + " wss://svc:SYNTHPWcut3021abcdefghijklmnop@provider.invalid/v1/listen?key=SYNTHKEYcut3021 refused"
		resp := &http.Response{StatusCode: http.StatusBadRequest, Status: "400 Bad Request", Body: io.NopCloser(strings.NewReader(body))}
		err := speechDialError(resp, nil)
		apiErr, ok := err.(*models.APIError)
		if !ok {
			t.Fatalf("pad %d: speechDialError returned %T", pad, err)
		}
		if strings.Contains(apiErr.Message, "SYNTH") {
			t.Errorf("pad %d: the front of a credential survived the cut: ...%s", pad, apiErr.Message[len(apiErr.Message)-80:])
		}
	}
	// Control: a long body with no credential keeps its first 4096 bytes.
	ctl := strings.Repeat("q", 5000)
	resp := &http.Response{StatusCode: http.StatusBadRequest, Status: "400 Bad Request", Body: io.NopCloser(strings.NewReader(ctl))}
	if got := speechDialError(resp, nil).(*models.APIError).Message; got != ctl[:4096] {
		t.Errorf("control: got %d bytes, want the first 4096", len(got))
	}
}
