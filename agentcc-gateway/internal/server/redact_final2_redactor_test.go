package server

// The URL shapes the one URL rule set (models.RedactCredentials) still
// missed, seen through the real router:
//   - a base_url whose password holds a "/", "?" or space: Go's parse error
//     quotes it, and the authority ends before the "@" (Go also repeats the
//     password's front as the port it could not read);
//   - an upstream error that echoes a URL with its credential after a comma
//     in an earlier query value, in the fragment, in a %-encoded URL held in
//     a query value, under a signed URL's name, or escaped twice.
// Status, type, code and every byte that is not the credential stay as they
// are without one.

import (
	"net/http"
	"strings"
	"testing"
)

func TestRedactFinal2BaseURLPasswordThatEndsTheAuthority(t *testing.T) {
	calls := []struct{ name, method, path, body string }{
		{"chat", http.MethodPost, "/v1/chat/completions", `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`},
		{"responses", http.MethodPost, "/v1/responses", `{"model":"gpt-4o","input":"hi"}`},
		{"create_run", http.MethodPost, "/v1/threads/thread_rf/runs", `{"assistant_id":"asst_rf"}`},
	}
	for _, call := range calls {
		control := objCall(t, rfGateway(t, "https://provider.invalid:abc"), call.method, call.path, rfKey, call.body, nil)
		controlErr := rfDecodeError(t, control.Body.String())
		for _, tc := range []struct{ name, baseURL string }{
			{"slash", "https://svc:SYNTHPW2901/slash@provider.invalid"},
			{"question_mark", "https://svc:SYNTHPW2902?qs@provider.invalid"},
			{"space", "https://svc:SYNTH PW2903@provider.invalid"},
		} {
			t.Run(call.name+"/"+tc.name, func(t *testing.T) {
				w := objCall(t, rfGateway(t, tc.baseURL), call.method, call.path, rfKey, call.body, nil)
				got := w.Body.String()
				if w.Code != control.Code {
					t.Errorf("status %d, want %d as without a credential: %s", w.Code, control.Code, got)
				}
				for _, secret := range []string{"SYNTH", "PW29", "slash", "?qs"} {
					if strings.Contains(got, secret) {
						t.Errorf("the base_url's credential %q reached the client:\n%s", secret, got)
					}
				}
				e := rfDecodeError(t, got)
				if e.Type != controlErr.Type || e.Code != controlErr.Code {
					t.Errorf("type/code = %s/%s, want %s/%s", e.Type, e.Code, controlErr.Type, controlErr.Code)
				}
				if call.name == "create_run" {
					// The Assistants call names the base URL by its scheme
					// and host only, read from the authority. A password
					// holding "/" or "?" puts its "@" past the authority, so
					// that base URL is named by the fixed wording.
					want := "https://provider.invalid "
					if tc.name != "space" {
						want = "base URL the provider base URL "
					}
					if !strings.Contains(e.Message, want) || strings.Contains(e.Message, "svc") {
						t.Errorf("the URL is not the base_url's scheme and host only: %q", e.Message)
					}
				} else if !strings.Contains(e.Message, "https://svc:REDACTED@provider.invalid/") {
					t.Errorf("the URL is not the base_url with its password removed: %q", e.Message)
				}
			})
		}
	}
}

func TestRedactFinal2UpstreamEchoedURL(t *testing.T) {
	const controlBody = `{"error":{"message":"could not fetch https://provider.invalid/o?fields=id,name&page=2 for image_url"}}`
	control := rfChatWithUpstreamError(t, controlBody)
	controlErr := rfDecodeError(t, control.Body.String())
	if !strings.Contains(controlErr.Message, "https://provider.invalid/o?fields=id,name&page=2 for image_url") {
		t.Fatalf("control: the upstream's message was changed: %q", controlErr.Message)
	}
	for _, tc := range []struct{ name, body, want string }{
		{"comma_in_an_earlier_value",
			`{"error":{"message":"could not fetch https://provider.invalid/o?fields=id,name&key=SYNTHQK2911 for image_url"}}`,
			`could not fetch https://provider.invalid/o?fields=id,name&key=REDACTED for image_url`},
		{"fragment",
			`{"error":{"message":"rejected fetching https://provider.invalid/cb#access_token=SYNTHAT2912&token_type=bearer"}}`,
			`rejected fetching https://provider.invalid/cb#access_token=REDACTED&token_type=bearer`},
		{"percent_encoded_nested_url",
			`{"error":{"message":"rejected fetching https://gw.invalid/cb?next=https%3A%2F%2Fu%3ASYNTHPW2913%40provider.invalid%2F"}}`,
			`rejected fetching https://gw.invalid/cb?next=https%3A%2F%2Fu%3AREDACTED%40provider.invalid%2F`},
		{"signed_url",
			`{"error":{"message":"rejected fetching https://provider.invalid/b/o?X-Amz-Date=1&X-Amz-Signature=SYNTHSG2914 expired"}}`,
			`rejected fetching https://provider.invalid/b/o?X-Amz-Date=1&X-Amz-Signature=REDACTED expired`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := rfChatWithUpstreamError(t, tc.body)
			got := w.Body.String()
			if w.Code != control.Code {
				t.Errorf("status %d, want %d as without a credential: %s", w.Code, control.Code, got)
			}
			if strings.Contains(got, "SYNTH") {
				t.Errorf("the upstream's credential reached the client:\n%s", got)
			}
			e := rfDecodeError(t, got)
			if e.Type != controlErr.Type || e.Code != controlErr.Code {
				t.Errorf("type/code = %s/%s, want %s/%s", e.Type, e.Code, controlErr.Type, controlErr.Code)
			}
			if !strings.Contains(e.Message, tc.want) {
				t.Errorf("message is not the upstream's with only its credential removed:\n got: %s\nwant it to contain: %s", e.Message, tc.want)
			}
		})
	}
}

// An upstream body that is not the OpenAI envelope becomes the message as
// written; a Go error body held in it as a string is escaped twice.
func TestRedactFinal2UpstreamDoublyEscapedURL(t *testing.T) {
	control := rfChatWithUpstreamError(t, `{"error":"{\"message\":\"GET https:\\/\\/provider.invalid\\/ failed\"}"}`)
	controlErr := rfDecodeError(t, control.Body.String())
	w := rfChatWithUpstreamError(t, `{"error":"{\"message\":\"GET https:\\/\\/u:SYNTHPW2915@provider.invalid\\/ failed\"}"}`)
	got := w.Body.String()
	if w.Code != control.Code {
		t.Errorf("status %d, want %d as without a credential: %s", w.Code, control.Code, got)
	}
	if strings.Contains(got, "SYNTH") {
		t.Errorf("the upstream's credential reached the client:\n%s", got)
	}
	e := rfDecodeError(t, got)
	if e.Type != controlErr.Type || e.Code != controlErr.Code {
		t.Errorf("type/code = %s/%s, want %s/%s", e.Type, e.Code, controlErr.Type, controlErr.Code)
	}
	if want := strings.Replace(controlErr.Message, `https:\\/\\/provider`, `https:\\/\\/u:REDACTED@provider`, 1); e.Message != want {
		t.Errorf("message is not the upstream body with only its credential removed:\n got: %s\nwant: %s", e.Message, want)
	}
}
