package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// repeatedKeyServer runs Secret Detection as a blocking input rule in front of
// a native Gemini provider (gemini-3.8-flash) and a translated OpenAI one
// (gpt-5.5). Both point at one upstream, which counts generation calls and
// keeps the body of the last one.
func repeatedKeyServer(t *testing.T) (*Server, *dialectUpstream, func() []byte) {
	t.Helper()
	up := &dialectUpstream{reply: "ok"}
	var mu sync.Mutex
	var forwarded []byte
	upSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if r.Method == http.MethodPost {
			mu.Lock()
			forwarded = body
			mu.Unlock()
		}
		// dialectUpstream reads the body again.
		r.Body = io.NopCloser(bytes.NewReader(body))
		up.ServeHTTP(w, r)
	}))
	t.Cleanup(upSrv.Close)
	srv := guardrailServer(t, upSrv, "pre")
	return srv, up, func() []byte {
		mu.Lock()
		defer mu.Unlock()
		return forwarded
	}
}

func postGenAI(srv *Server, model, action, body string) *httptest.ResponseRecorder {
	path := "/v1beta/models/" + model + ":" + action
	if action == "streamGenerateContent" {
		path += "?alt=sse"
	}
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

// genaiUnicodeEscaped spells every character of s as a JSON unicode escape: a
// backslash, the letter u and four hex digits.
func genaiUnicodeEscaped(s string) string {
	var b strings.Builder
	for _, r := range s {
		fmt.Fprintf(&b, "%cu%04x", rune(0x5c), r)
	}
	return b.String()
}

// Guardrails read the last value of a repeated key, and a provider may act on
// the first. Each body puts a secret, or a second value, where only a reader
// keeping the first would find it. Every one is refused with 400 before
// inspection, and nothing reaches the upstream.
func TestGenAIRefusesRepeatedKeys(t *testing.T) {
	if got, want := genaiUnicodeEscaped("c"), string(rune(0x5c))+"u0063"; got != want {
		t.Fatalf("genaiUnicodeEscaped(c) = %q, want %q", got, want)
	}
	secret := "deploy with " + awsKey
	clean := `{"role":"user","parts":[{"text":"deploy it"}]}`
	cases := []struct{ name, model, body string }{
		{"native/contents twice", "gemini-3.8-flash",
			`{"contents":[{"role":"user","parts":[{"text":"` + secret + `"}]}],"contents":[` + clean + `]}`},
		{"native/text twice in one part", "gemini-3.8-flash",
			`{"contents":[{"role":"user","parts":[{"text":"` + secret + `","text":"deploy it"}]}]}`},
		{"native/contents twice, differing only in case", "gemini-3.8-flash",
			`{"contents":[{"role":"user","parts":[{"text":"` + secret + `"}]}],"Contents":[` + clean + `]}`},
		{"native/text twice in one part, differing only in case", "gemini-3.8-flash",
			`{"contents":[{"role":"user","parts":[{"text":"` + secret + `","Text":"deploy it"}]}]}`},
		{"native/contents twice, one escaped", "gemini-3.8-flash",
			`{"contents":[{"role":"user","parts":[{"text":"` + secret + `"}]}],"` + genaiUnicodeEscaped("c") + `ontents":[` + clean + `]}`},
		{"native/systemInstruction twice", "gemini-3.8-flash",
			`{"systemInstruction":{"parts":[{"text":"` + secret + `"}]},"systemInstruction":{"parts":[{"text":"be brief"}]},"contents":[` + clean + `]}`},
		{"native/generationConfig field twice", "gemini-3.8-flash",
			`{"contents":[` + clean + `],"generationConfig":{"temperature":0.1,"temperature":0.2}}`},
		{"translated/contents twice", "gpt-5.5",
			`{"contents":[{"role":"user","parts":[{"text":"` + secret + `"}]}],"contents":[` + clean + `]}`},
		{"native/function call arguments differing only in case", "gemini-3.8-flash",
			`{"contents":[{"role":"user","parts":[{"text":"look it up"}]},{"role":"model","parts":[{"functionCall":{"name":"lookup","args":{"q":"` + secret + `","Q":"first"}}}]},{"role":"user","parts":[{"functionResponse":{"name":"lookup","response":{"r":"sunny"}}}]}]}`},
		{"translated/function call argument twice", "gpt-5.5",
			`{"contents":[{"role":"user","parts":[{"text":"look it up"}]},{"role":"model","parts":[{"functionCall":{"name":"lookup","args":{"q":"first","q":"second"}}}]},{"role":"user","parts":[{"functionResponse":{"name":"lookup","response":{"r":"sunny"}}}]}]}`},
	}
	srv, up, forwarded := repeatedKeyServer(t)
	for _, action := range []string{"generateContent", "streamGenerateContent"} {
		for _, tc := range cases {
			t.Run(action+"/"+tc.name, func(t *testing.T) {
				w := postGenAI(srv, tc.model, action, tc.body)
				if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "INVALID_ARGUMENT") || !strings.Contains(w.Body.String(), "repeats the JSON key") {
					t.Fatalf("status %d; want 400 INVALID_ARGUMENT for a repeated key: %s", w.Code, w.Body.String())
				}
				if n := up.served(); n != 0 || forwarded() != nil {
					t.Fatalf("upstream called %d times; want none for a refused request", n)
				}
			})
		}
	}
}

// embedContent and countTokens forward the body as sent and bill on a parse of
// it, so a repeated key is refused there too, before anything is sent.
func TestGenAINativeOnlyActionsRefuseRepeatedKeys(t *testing.T) {
	body := `{"content":{"parts":[{"text":"first"}]},"content":{"parts":[{"text":"second"}]}}`
	for _, action := range []string{"embedContent", "countTokens"} {
		t.Run(action, func(t *testing.T) {
			srv, _, forwarded := repeatedKeyServer(t)
			w := postGenAI(srv, "gemini-3.8-flash", action, body)
			if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "repeats the JSON key") {
				t.Fatalf("status %d; want 400 for a repeated key: %s", w.Code, w.Body.String())
			}
			if got := forwarded(); got != nil {
				t.Fatalf("upstream got a body for a refused request: %s", got)
			}
		})
	}
}

// A body without a repeated key is forwarded byte for byte as sent, its
// whitespace, escapes and number spelling included, while the same keys recur
// in sibling objects and at different depths.
func TestGenAINativeForwardsUniqueKeyBodyAsSent(t *testing.T) {
	body := `{
  "systemInstruction": {"parts": [{"text": "be brief"}]},
  "contents": [
    {"role": "user", "parts": [{"text": "first"}, {"text": "second"}]},
    {"role": "model", "parts": [{"text": "reply"}]},
    {"role": "user", "parts": [{"text": "` + genaiUnicodeEscaped("h") + `ello"}]}
  ],
  "generationConfig": {"temperature": 0.50, "maxOutputTokens": 16}
}`
	for _, action := range []string{"generateContent", "streamGenerateContent"} {
		t.Run(action, func(t *testing.T) {
			srv, up, forwarded := repeatedKeyServer(t)
			w := postGenAI(srv, "gemini-3.8-flash", action, body)
			if w.Code != http.StatusOK || up.served() != 1 {
				t.Fatalf("status %d, upstream calls %d; want 200 and one: %s", w.Code, up.served(), w.Body.String())
			}
			if got := forwarded(); !bytes.Equal(got, []byte(body)) {
				t.Fatalf("upstream got a different body:\n%s\nwant:\n%s", got, body)
			}
		})
	}
}

// bodyRefusalMarker is a value in each refused body below. No refusal names it.
const bodyRefusalMarker = "marker-value-not-reported"

// genaiBodyRefusalCases are bodies refused before they are read for anything
// else, each with the exact message it is refused with. Only a repeated key's
// message names anything from the body, and that is the key's path.
var genaiBodyRefusalCases = []struct{ name, body, message string }{
	{"repeated key", `{"contents":[{"role":"user","parts":[{"text":"` + bodyRefusalMarker + `"}]}],"Contents":[{"role":"user","parts":[{"text":"deploy it"}]}]}`,
		"request repeats the JSON key Contents"},
	{"repeated key in a part", `{"contents":[{"role":"user","parts":[{"text":"` + bodyRefusalMarker + `","text":"deploy it"}]}]}`,
		"request repeats the JSON key contents[0].parts[0].text"},
	{"malformed", `{"contents":[{"role":"user","parts":[{"text":"` + bodyRefusalMarker + `"}]}]`,
		"request body is not valid JSON"},
	{"trailing data", `{"contents":[{"role":"user","parts":[{"text":"deploy it"}]}]} "` + bodyRefusalMarker + `"`,
		"request body has data after its JSON value"},
	{"nested too deeply", strings.Repeat(`{"a":`, 200) + `"` + bodyRefusalMarker + `"` + strings.Repeat("}", 200),
		"request JSON is nested too deeply"},
}

// genaiErrorBody is a Google error response.
type genaiErrorBody struct {
	Error struct {
		Code    int    `json:"code"`
		Message string `json:"message"`
		Status  string `json:"status"`
	} `json:"error"`
}

func decodeGenAIError(t *testing.T, w *httptest.ResponseRecorder) genaiErrorBody {
	t.Helper()
	var body genaiErrorBody
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatalf("status %d: not a GenAI error body (%v): %s", w.Code, err, w.Body.String())
	}
	return body
}

// checkBodyRefusal fails unless w is a 400 INVALID_ARGUMENT carrying message
// exactly, with the marker value nowhere in it.
func checkBodyRefusal(t *testing.T, w *httptest.ResponseRecorder, message string) {
	t.Helper()
	got := decodeGenAIError(t, w)
	if w.Code != http.StatusBadRequest || got.Error.Code != http.StatusBadRequest || got.Error.Status != "INVALID_ARGUMENT" || got.Error.Message != message {
		t.Fatalf("status %d, error %d %s %q; want 400 INVALID_ARGUMENT %q", w.Code, got.Error.Code, got.Error.Status, got.Error.Message, message)
	}
	if strings.Contains(w.Body.String(), bodyRefusalMarker) {
		t.Fatalf("refusal names a value from the body: %s", w.Body.String())
	}
}

// Every action answers a refused body with 400 INVALID_ARGUMENT and its own
// message, and nothing reaches the upstream.
func TestGenAIBodyRefusalMessages(t *testing.T) {
	srv, up, forwarded := repeatedKeyServer(t)
	for _, action := range []string{"generateContent", "streamGenerateContent", "countTokens", "embedContent"} {
		for _, tc := range genaiBodyRefusalCases {
			t.Run(action+"/"+tc.name, func(t *testing.T) {
				checkBodyRefusal(t, postGenAI(srv, "gemini-3.8-flash", action, tc.body), tc.message)
				if n := up.served(); n != 0 || forwarded() != nil {
					t.Fatalf("upstream called %d times; want none for a refused body", n)
				}
			})
		}
	}
}

// The body is checked before the model is looked up: a refused body to a model
// no provider serves gets the body's 400, not the model's own answer.
func TestGenAIRefusesRepeatedKeyBeforeModelLookup(t *testing.T) {
	const unmapped = "unmapped-model-for-refusal"
	clean := `{"contents":[{"role":"user","parts":[{"text":"deploy it"}]}]}`
	repeat := genaiBodyRefusalCases[0]
	srv, up, forwarded := repeatedKeyServer(t)
	for _, action := range []string{"generateContent", "streamGenerateContent", "countTokens", "embedContent"} {
		t.Run(action, func(t *testing.T) {
			// Control: with a clean body the model is not found.
			w := postGenAI(srv, unmapped, action, clean)
			if w.Code < http.StatusBadRequest || w.Code == http.StatusBadRequest || strings.Contains(w.Body.String(), "repeats the JSON key") {
				t.Fatalf("clean body to an unmapped model: status %d; want the model's own error: %s", w.Code, w.Body.String())
			}
			checkBodyRefusal(t, postGenAI(srv, unmapped, action, repeat.body), repeat.message)
			if n := up.served(); n != 0 || forwarded() != nil {
				t.Fatalf("upstream called %d times; want none", n)
			}
		})
	}
}

// A selected blocking input policy makes the release boundary replace any
// error it cannot vouch for with a generic one. A body refusal is raised by
// the gateway and names no value, so it keeps its status and message there,
// and nothing is dispatched.
func TestGenAIBodyRefusalsKeepTheirMessageUnderSelectedInputPolicy(t *testing.T) {
	const unmapped = "unmapped-model-for-refusal"
	srv, calls := projectionR3Server(t, "pre", "enforce", "")
	for _, action := range []string{"generateContent", "streamGenerateContent"} {
		t.Run(action+"/control", func(t *testing.T) {
			// The unmapped model's own error quotes its name; here it is
			// replaced, which shows the boundary is in force.
			w := routeR2Send(srv, "/v1beta/models/"+unmapped+":"+action, `{"contents":[{"role":"user","parts":[{"text":"deploy it"}]}]}`, "a")
			if w.Code < http.StatusBadRequest || w.Code == http.StatusBadRequest || strings.Contains(w.Body.String(), unmapped) {
				t.Fatalf("status %d; want a replaced error without the model name: %s", w.Code, w.Body.String())
			}
		})
		for _, tc := range genaiBodyRefusalCases {
			t.Run(action+"/"+tc.name, func(t *testing.T) {
				checkBodyRefusal(t, routeR2Send(srv, "/v1beta/models/gemini-3.8-flash:"+action, tc.body, "a"), tc.message)
				if n := calls.Load(); n != 0 {
					t.Fatalf("upstream called %d times; want none for a refused body", n)
				}
			})
		}
		t.Run(action+"/unmapped model", func(t *testing.T) {
			repeat := genaiBodyRefusalCases[0]
			checkBodyRefusal(t, routeR2Send(srv, "/v1beta/models/"+unmapped+":"+action, repeat.body, "a"), repeat.message)
			if n := calls.Load(); n != 0 {
				t.Fatalf("upstream called %d times; want none for a refused body", n)
			}
		})
	}
}

// The release boundary keeps a body refusal's code, type and message only when
// the gateway's constructor made it. The same code on any other error, an
// upstream's say, is replaced along with its message.
func TestSafeInspectionErrorKeepsOnlyMarkedJSONBodyRefusals(t *testing.T) {
	const marker = "marker-text-not-released"
	message := "request repeats the JSON key contents[0].parts[0].text"
	fixed := map[string]string{
		"repeated_json_key":  message,
		"malformed_json":     genaifmt.ErrInvalidJSON.Error(),
		"trailing_json_data": genaifmt.ErrTrailingData.Error(),
		"json_too_deep":      genaifmt.ErrNestedTooDeep.Error(),
	}
	for _, code := range []string{"repeated_json_key", "malformed_json", "trailing_json_data", "json_too_deep"} {
		safe := safeInspectionError(models.ErrJSONBodyRefusal(code, message))
		if safe.Status != http.StatusBadRequest || safe.Code != code || safe.Type != models.ErrTypeInvalidRequest || safe.Message != fixed[code] {
			t.Errorf("%s: got %d %q %q %q; want it kept with %q", code, safe.Status, safe.Type, safe.Code, safe.Message, fixed[code])
		}
		if code != "repeated_json_key" {
			// Only the repeated-key refusal keeps the message it was raised with.
			if got := safeInspectionError(models.ErrJSONBodyRefusal(code, marker)); strings.Contains(got.Message, marker) {
				t.Errorf("marked %s released its raised message %q", code, got.Message)
			}
		}
		for _, unmarked := range []*models.APIError{
			models.ErrBadRequest(code, marker),
			{Status: http.StatusBadRequest, Type: models.ErrTypeInvalidRequest, Code: code, Message: marker},
		} {
			if replaced := safeInspectionError(unmarked); replaced.Code != "request_failed" || strings.Contains(replaced.Message, marker) {
				t.Errorf("unmarked %s: got %q %q; want request_failed without the message", code, replaced.Code, replaced.Message)
			}
		}
	}
}

// Through the inspection writer with input inspection required, a body
// refusal written as an APIError keeps its message in the Google envelope; the
// same text written as an untyped error does not.
func TestInspectionWriterKeepsGenAIBodyRefusal(t *testing.T) {
	message := "request repeats the JSON key contents[0].parts[0].text"
	write := func(typed bool) *httptest.ResponseRecorder {
		state := models.NewInspectionState(textInspection("generateContent"))
		state.BindPrincipal("org", "key")
		state.Require(models.InspectionInput)
		dst := httptest.NewRecorder()
		guard, w := newInspectionWriter(dst, state)
		if typed {
			genaifmt.WriteAPIError(w, models.ErrJSONBodyRefusal("repeated_json_key", message))
		} else {
			genaifmt.WriteError(w, http.StatusBadRequest, "INVALID_ARGUMENT", message)
		}
		guard.finish()
		return dst
	}
	checkBodyRefusal(t, write(true), message)
	untyped := write(false)
	if got := decodeGenAIError(t, untyped); untyped.Code != http.StatusBadRequest || got.Error.Status != "INVALID_ARGUMENT" || got.Error.Message == message {
		t.Fatalf("untyped error: status %d, %s %q; want 400 INVALID_ARGUMENT with the message replaced", untyped.Code, got.Error.Status, got.Error.Message)
	}
}
