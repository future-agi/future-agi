package server

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

const (
	aPicture    = `{"created":7,"data":[{"b64_json":"cGlj"}],"output_format":"webp","background":"transparent","usage":{"input_tokens":14,"output_tokens":1056,"total_tokens":1070}}`
	aTranscript = `{"text":"good day","usage":{"type":"duration","seconds":2}}`
)

// mediaVendor keeps what each picture, speech or transcription call carried, beside the
// fields that the gateway knows, and answers it. It refuses calls that carry refuses.
type mediaVendor struct {
	refuses string
	status  int
	calls   []map[string]string
}

func (v *mediaVendor) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	call := map[string]string{}
	if strings.HasPrefix(r.Header.Get("Content-Type"), "multipart/") {
		_ = r.ParseMultipartForm(1 << 20)
		for name, values := range r.MultipartForm.Value {
			call[name] = strings.Join(values, "|")
		}
	} else {
		fields := map[string]json.RawMessage{}
		body, _ := io.ReadAll(r.Body)
		_ = json.Unmarshal(body, &fields)
		for name, value := range fields {
			call[name] = string(value)
		}
	}
	for _, known := range []string{"model", "prompt", "input", "voice", "response_format"} {
		delete(call, known)
	}
	v.calls = append(v.calls, call)
	w.Header().Set("Content-Type", "application/json")
	if _, refused := call[v.refuses]; refused || v.refuses == "all" {
		w.WriteHeader(v.status)
		fmt.Fprint(w, `{"error":{"message":"synthetic: Unknown parameter","type":"invalid_request_error"}}`)
		return
	}
	switch {
	case strings.HasSuffix(r.URL.Path, "/images/generations"):
		fmt.Fprint(w, aPicture)
	case strings.HasSuffix(r.URL.Path, "/audio/speech"):
		w.Header().Set("Content-Type", "audio/mpeg")
		fmt.Fprint(w, "sound")
	default:
		fmt.Fprint(w, aTranscript)
	}
}

// sendMedia sends fields to path: as a form for a transcription, else as JSON.
func sendMedia(t *testing.T, srv *Server, path string, fields map[string]any) *httptest.ResponseRecorder {
	t.Helper()
	var body bytes.Buffer
	contentType := "application/json"
	if strings.HasSuffix(path, "/transcriptions") {
		form := multipart.NewWriter(&body)
		file, _ := form.CreateFormFile("file", "a.wav")
		_, _ = file.Write(buildPCM16MonoWAV(16000, 16000))
		for name, value := range fields {
			values, many := value.([]string)
			if !many {
				values = []string{fmt.Sprint(value)}
			}
			for _, one := range values {
				_ = form.WriteField(name, one)
			}
		}
		_ = form.Close()
		contentType = form.FormDataContentType()
	} else if err := json.NewEncoder(&body).Encode(fields); err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodPost, path, &body)
	req.Header.Set("Authorization", "Bearer sk-openai-audio")
	req.Header.Set("Content-Type", contentType)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

var mediaRequests = []struct {
	name, path string
	basic      map[string]any
	options    map[string]any
	sent       map[string]string
}{
	{"picture", "/v1/images/generations", map[string]any{"prompt": "a ferry"},
		map[string]any{"background": "transparent", "output_compression": 50, "moderation": "low"},
		map[string]string{"background": `"transparent"`, "output_compression": "50", "moderation": `"low"`}},
	{"speech", "/v1/audio/speech", map[string]any{"input": "good day", "voice": "alloy"},
		map[string]any{"instructions": "Speak slowly"}, map[string]string{"instructions": `"Speak slowly"`}},
	{"speech in pieces", "/v1/audio/speech/stream", map[string]any{"input": "good day", "voice": "alloy"},
		map[string]any{"instructions": "Speak slowly"}, map[string]string{"instructions": `"Speak slowly"`}},
	{"transcription", "/v1/audio/transcriptions", map[string]any{},
		map[string]any{"chunking_strategy": "auto", "known_speaker_names[]": []string{"Ada", "Ben"}, "include[]": "logprobs"},
		map[string]string{"chunking_strategy": "auto", "known_speaker_names[]": "Ada|Ben", "include[]": "logprobs"}},
}

func mediaFields(parts ...map[string]any) map[string]any {
	fields := map[string]any{"model": "whisper-1"}
	for _, part := range parts {
		for name, value := range part {
			fields[name] = value
		}
	}
	return fields
}

// The options of a picture or sound call that the gateway does not know reach the
// provider as the caller sent them.
func TestMediaOptionsReachTheProvider(t *testing.T) {
	for _, tc := range mediaRequests {
		t.Run(tc.name, func(t *testing.T) {
			vendor := &mediaVendor{}
			srv, _ := newOpenAIAudioTestServer(t, vendor.ServeHTTP)
			w := sendMedia(t, srv, tc.path, mediaFields(tc.basic, tc.options))
			if w.Code != http.StatusOK || len(vendor.calls) != 1 || !reflect.DeepEqual(vendor.calls[0], tc.sent) {
				t.Errorf("%d, the provider got %v, want %v: %.200s", w.Code, vendor.calls, tc.sent, w.Body)
			}
			if drops := w.Header().Get("x-agentcc-translation-drops"); drops != "" {
				t.Errorf("the answer says that %s was left out", drops)
			}
		})
	}
}

// Such options were left out before. A call that a provider refuses for them is sent
// once more without, and the answer names them. Any other failure is the answer.
func TestAMediaCallIsNotRefusedForItsOptions(t *testing.T) {
	for _, tc := range mediaRequests {
		for _, how := range []struct {
			name, refuses string
			status        int
			calls, code   int
		}{
			{"400 for the option", "one", http.StatusBadRequest, 2, http.StatusOK},
			{"422 for the option", "one", http.StatusUnprocessableEntity, 2, http.StatusOK},
			{"400 for both", "all", http.StatusBadRequest, 2, 0},
			{"429", "one", http.StatusTooManyRequests, 1, 0},
			{"500", "one", http.StatusInternalServerError, 1, 0},
		} {
			t.Run(tc.name+"/"+how.name, func(t *testing.T) {
				vendor := &mediaVendor{refuses: how.refuses, status: how.status}
				names := []string{}
				for name := range tc.options {
					names = append(names, name)
				}
				if vendor.refuses == "one" {
					vendor.refuses = names[0]
				}
				srv, _ := newOpenAIAudioTestServer(t, vendor.ServeHTTP)
				w := sendMedia(t, srv, tc.path, mediaFields(tc.basic, tc.options))
				if len(vendor.calls) != how.calls || (w.Code == http.StatusOK) != (how.code == http.StatusOK) {
					t.Fatalf("%d after %d calls, want %d: %.200s", w.Code, len(vendor.calls), how.calls, w.Body)
				}
				if how.calls == 2 && len(vendor.calls[1]) != 0 {
					t.Errorf("the second call carried %v", vendor.calls[1])
				}
				if how.code == http.StatusOK {
					for _, name := range names {
						if !strings.Contains(w.Header().Get("x-agentcc-translation-drops"), name) {
							t.Errorf("the answer names %q, not %s", w.Header().Get("x-agentcc-translation-drops"), name)
						}
					}
				}
			})
		}
	}
}

// A request that asks for a stream gets the API's events, made from the whole answer.
// The provider is not asked for a stream.
func TestAMediaCallThatAsksForAStreamGetsEvents(t *testing.T) {
	for _, tc := range []struct {
		name, path string
		fields     map[string]any
		want       []string
	}{
		{"picture", "/v1/images/generations", map[string]any{"prompt": "a ferry", "stream": true, "partial_images": 2},
			[]string{"event: image_generation.completed\n", `"b64_json":"cGlj"`, `"output_format":"webp"`, `"output_tokens":1056`}},
		{"transcription", "/v1/audio/transcriptions", map[string]any{"stream": "true"},
			[]string{"event: transcript.text.delta\ndata: {\"delta\":\"good day\"", "event: transcript.text.done\n", `"text":"good day"`, `"seconds":2`}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			vendor := &mediaVendor{}
			srv, _ := newOpenAIAudioTestServer(t, vendor.ServeHTTP)
			w := sendMedia(t, srv, tc.path, mediaFields(tc.fields))
			if w.Code != http.StatusOK || w.Header().Get("Content-Type") != "text/event-stream" || len(vendor.calls) != 1 || len(vendor.calls[0]) != 0 {
				t.Fatalf("%d %s, the provider got %v: %s", w.Code, w.Header().Get("Content-Type"), vendor.calls, w.Body)
			}
			for _, want := range tc.want {
				if !strings.Contains(w.Body.String(), want) {
					t.Errorf("no %q in %s", want, w.Body)
				}
			}
			if left := w.Header().Get("x-agentcc-translation-drops"); (tc.name == "picture") != (left == "partial_images") {
				t.Errorf("left out: %q", left)
			}
		})
	}
	speakers := transcriptEvents(&models.TranscriptionResponse{Body: []byte(`{"text":"a b","segments":[{"id":"s0","speaker":"Ada","text":"a"},{"id":"s1","speaker":"Ben","text":"b"}]}`)})
	if len(speakers) != 3 || speakers[1]["speaker"] != "Ben" || speakers[1]["type"] != "transcript.text.segment" || speakers[2]["type"] != "transcript.text.done" {
		t.Errorf("events of a transcript with speakers: %v", speakers)
	}
	if other := transcriptEvents(&models.TranscriptionResponse{Body: []byte("1\n00:00:00,000 --> 00:00:01,000\ngood day\n")}); other != nil {
		t.Errorf("events of a transcript that is not JSON: %v", other)
	}
}

type optionsProvider struct {
	providers.Provider
	takes bool
}

func (p optionsProvider) TakesMediaOptions() bool { return p.takes }

// On credits, and for a provider of another API, the options stay out and are named.
func TestMediaOptionsStayOutWhereTheyCannotGo(t *testing.T) {
	names := []string{"background", "bad\r\nname"}
	for _, tc := range []struct {
		name, billing string
		provider      providers.Provider
		with          bool
		drops         string
	}{
		{"own key", billingBYOK, optionsProvider{takes: true}, true, ""},
		{"credits", billingManaged, optionsProvider{takes: true}, false, "background,a field with another name"},
		{"another API", billingBYOK, optionsProvider{}, false, "background,a field with another name"},
		{"an API that says nothing", billingBYOK, struct{ providers.Provider }{}, false, "background,a field with another name"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata["billing_mode"] = tc.billing
			var asked []bool
			_, err := sendWithOptions(rc, tc.provider, names, nil, func(with bool) (int, error) { asked = append(asked, with); return 0, errors.New("synthetic: down") })
			if err == nil || !reflect.DeepEqual(asked, []bool{tc.with}) {
				t.Errorf("asked %v, %v, want once with the options: %v", asked, err, tc.with)
			}
			if drops := rc.Metadata["translation_drops"]; drops != tc.drops {
				t.Errorf("named %q, want %q", drops, tc.drops)
			}
		})
	}
}

// The checks read the texts of the options, and rewrite them where the provider reads
// them. A policy of a key reads them too.
func TestChecksReadTheTextsOfMediaOptions(t *testing.T) {
	var speech models.SpeechRequest
	if err := json.Unmarshal([]byte(`{"model":"m","input":"hi","voice":"v","instructions":"write to alice@example.com","extra":{"notes":["call bob","x"],"n":3},"reference":"data:audio/wav;base64,AAAA"}`), &speech); err != nil {
		t.Fatal(err)
	}
	var texts []string
	for _, message := range speechGuardrailRequest(&speech).Messages {
		texts = append(texts, message.Role+" "+string(message.Content))
	}
	if want := []string{`user "hi"`, `user "call bob"`, `user "x"`, `system "write to alice@example.com"`}; !reflect.DeepEqual(texts, want) {
		t.Errorf("a policy reads %q, want %q", texts, want)
	}
	const path, instructed = "/v1/audio/speech", `{"model":"gpt-4o","input":"good day","voice":"alloy","instructions":"write to alice@example.com"}`
	g, calls := newRequestCheckGateway(t, postBlockSetup{orgRequestCheck: requestCheck})
	if code, body := g.do(t, path, instructed); code != http.StatusForbidden || calls.count() != 0 {
		t.Errorf("an instruction that a check blocks: %d after %d calls: %s", code, calls.count(), body)
	}
	g, calls = newRequestCheckGateway(t, postBlockSetup{orgRequestCheck: requestCheck, requestAction: "redact"})
	g.do(t, path, instructed)
	if calls.count() != 1 || strings.Contains(calls.bodies[0], "alice") || !strings.Contains(calls.bodies[0], `"instructions":"write to `) || !strings.Contains(calls.bodies[0], `"input":"good day"`) {
		t.Errorf("an instruction that a check rewrites went out as %v", calls.bodies)
	}
}
