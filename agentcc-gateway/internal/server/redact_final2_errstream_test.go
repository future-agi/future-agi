package server

// A provider's error that arrives after a stream has started, or that fails an
// async job, carries the provider's own text in more than its message: the
// adapters build error.code from the upstream's error type or status
// ("provider_" + that text), and an adapter's parsed error copies the
// upstream's type, code and metadata as they are. A URL credential in any of
// those fields must not reach the client on the OpenAI-format in-band SSE
// error event, the Anthropic-format translated stream's error event, or the
// GET /v1/async/{job_id} body. Everything else - status, framing, the
// enumerated type, the error's other fields - stays as it was, and an error
// with no credential is relayed byte for byte as before.

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// rf2esCredentialURLs are the forms a credential takes in a URL, all
// synthetic. None holds a character a provider's error type or status could
// not carry through JSON.
var rf2esCredentialURLs = []struct{ name, url string }{
	{"query key", "https://provider.invalid/x?key=SYNTHKEYes0001"},
	{"query sig", "https://provider.invalid/blob?sv=1&sig=SYNTHSIGes0002"},
	{"query api_key", "https://provider.invalid/v1?api_key=SYNTHAPIKEYes0003"},
	{"query access_token", "https://provider.invalid/v1?access_token=SYNTHATes0004"},
	{"userinfo user and password", "https://svc:SYNTHPWes0005@provider.invalid/x"},
	{"userinfo token only", "https://SYNTHUTes0006@provider.invalid/x"},
	{"query with a bad escape", "https://provider.invalid/x?key=SYNTHBEes0007&q=%zz"},
}

// rf2esUpstream streams one chunk of output in Anthropic or Gemini format and
// then the provider's own error event whose error type (Anthropic) or status
// (Gemini) is kind.
func rf2esUpstream(t *testing.T, kind string) *httptest.Server {
	t.Helper()
	quoted, err := json.Marshal(kind)
	if err != nil {
		t.Fatal(err)
	}
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		if r.Method != http.MethodPost {
			io.WriteString(w, `{"data":[],"models":[]}`)
			return
		}
		var head, failure string
		switch {
		case strings.HasSuffix(r.URL.Path, "/messages"):
			head = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n" +
				"event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n" +
				"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"hello there\"}}\n\n"
			failure = "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":" + string(quoted) + ",\"message\":\"boom\"}}\n\n"
		case strings.HasSuffix(r.URL.Path, ":streamGenerateContent"):
			head = "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hello there\"}]}}],\"modelVersion\":\"gemini-3.7-flash\"}\n\n"
			failure = "data: {\"error\":{\"code\":500,\"message\":\"boom\",\"status\":" + string(quoted) + "}}\n\n"
		default:
			http.Error(w, "unexpected path "+r.URL.Path, http.StatusNotFound)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, head)
		w.(http.Flusher).Flush()
		time.Sleep(50 * time.Millisecond)
		io.WriteString(w, failure)
		w.(http.Flusher).Flush()
	}))
	t.Cleanup(ts.Close)
	return ts
}

type rf2esResult struct {
	status      int
	contentType string
	body        string
	errFrame    string
	errType     string
	errCode     string
	errMessage  string
}

// rf2esStream sends route through the real router to an upstream that fails
// mid-stream with kind, and decodes the stream's last event, the error.
// anthropic says the error event is Anthropic-framed (event: error).
func rf2esStream(t *testing.T, route streamRoute, kind string, anthropic bool) rf2esResult {
	t.Helper()
	gateway := streamingGateway(t, rf2esUpstream(t, kind).URL)
	resp, body := postStream(t, gateway, route, nil)
	res := rf2esResult{status: resp.StatusCode, contentType: resp.Header.Get("Content-Type"), body: body}
	if !strings.HasSuffix(body, "\n\n") {
		t.Fatalf("the stream does not end with a complete event:\n%q", body)
	}
	frames := strings.Split(strings.TrimSuffix(body, "\n\n"), "\n\n")
	res.errFrame = frames[len(frames)-1]
	frame := res.errFrame
	if anthropic {
		var ok bool
		if frame, ok = strings.CutPrefix(frame, "event: error\n"); !ok {
			t.Fatalf("the last event is not an Anthropic error event:\n%q\nbody:\n%s", res.errFrame, body)
		}
	}
	data, ok := strings.CutPrefix(frame, "data: ")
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
	return res
}

type rf2esRoute struct {
	provider  string
	route     streamRoute
	anthropic bool
}

func rf2esRoutes() []rf2esRoute {
	var out []rf2esRoute
	for _, p := range []struct{ name, model string }{
		{"anthropic", "claude-sonnet-5-5"},
		{"gemini", "gemini-3.7-flash"},
	} {
		out = append(out,
			rf2esRoute{p.name, streamRoute{"chat completions", "/v1/chat/completions", `{"model":"` + p.model + `","stream":true,"messages":[{"role":"user","content":"hi"}]}`}, false},
			rf2esRoute{p.name, streamRoute{"text completions", "/v1/completions", `{"model":"` + p.model + `","prompt":"hi","stream":true}`}, false},
		)
	}
	// A gemini model on /v1/messages takes the translated (canonical) route,
	// whose error event anthropicfmt.StreamErrorEvent builds.
	out = append(out, rf2esRoute{"gemini", streamRoute{"messages translated", "/v1/messages",
		`{"model":"gemini-3.7-flash","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}`}, true})
	return out
}

// The upstream's error type or status becomes error.code on the in-band error
// event of /v1/chat/completions, /v1/completions and the translated
// /v1/messages stream. A credential URL there must be redacted as
// models.WriteError redacts a code; the rest of the event is the control's.
func TestRedactFinal2ErrStreamCodeFromProviderKind(t *testing.T) {
	for _, rc := range rf2esRoutes() {
		t.Run(rc.provider+"/"+rc.route.name, func(t *testing.T) {
			const controlKind = "https://provider.invalid/x/overloaded"
			control := rf2esStream(t, rc.route, controlKind, rc.anthropic)
			t.Run("control relayed unchanged", func(t *testing.T) {
				if control.status != http.StatusOK || !strings.HasPrefix(control.contentType, "text/event-stream") {
					t.Errorf("status %d %q, want 200 text/event-stream", control.status, control.contentType)
				}
				if control.errCode != "provider_"+controlKind {
					t.Errorf("error code %q, want the provider's own %q", control.errCode, "provider_"+controlKind)
				}
				if control.errMessage != "boom" {
					t.Errorf("error message %q, want %q", control.errMessage, "boom")
				}
			})
			for _, cred := range rf2esCredentialURLs {
				t.Run(cred.name, func(t *testing.T) {
					got := rf2esStream(t, rc.route, cred.url, rc.anthropic)
					if strings.Contains(got.body, "SYNTH") {
						t.Errorf("the credential reached the client:\n%s", got.errFrame)
					}
					if want := "provider_" + models.RedactCredentials(cred.url); got.errCode != want {
						t.Errorf("error code %q, want %q", got.errCode, want)
					}
					if got.status != control.status || got.contentType != control.contentType {
						t.Errorf("status %d %q, want the control's %d %q", got.status, got.contentType, control.status, control.contentType)
					}
					if got.errType != control.errType || got.errMessage != control.errMessage {
						t.Errorf("type/message %q/%q, want the control's %q/%q", got.errType, got.errMessage, control.errType, control.errMessage)
					}
					if strings.Contains(got.body, "data: [DONE]") {
						t.Errorf("a failed stream sent [DONE]:\n%s", got.body)
					}
				})
			}
		})
	}
}

// rf2esAsyncJobError queues an async job whose provider fails with apiErr and
// returns GET /v1/async/{job_id}'s body and its decoded error.
func rf2esAsyncJobError(t *testing.T, apiErr *models.APIError) (string, map[string]any) {
	t.Helper()
	body, _ := asyncFailedJobBody(t, apiErr)
	var job struct {
		Error map[string]any `json:"error"`
	}
	if err := json.Unmarshal([]byte(body), &job); err != nil || job.Error == nil {
		t.Fatalf("job body has no error: %v; body %s", err, body)
	}
	return body, job.Error
}

func rf2esLiteral(typ, code string, meta any) *models.APIError {
	return &models.APIError{
		Status:         http.StatusBadRequest,
		Type:           typ,
		Code:           code,
		Message:        "upstream said no",
		Metadata:       meta,
		UpstreamStatus: http.StatusBadRequest,
		ProviderStatus: http.StatusBadRequest,
		Provider:       "redact-fixture",
	}
}

// A provider's parsed error (a struct literal, as the openai adapter builds
// one) keeps the upstream's type, code and metadata as it gave them. GET
// /v1/async/{job_id} must redact a credential URL in each of them as
// models.WriteError does, and leave every other field and every
// credential-free value as it was.
func TestRedactFinal2ErrStreamAsyncJobErrorFields(t *testing.T) {
	controlBody, control := rf2esAsyncJobError(t, rf2esLiteral("invalid_request_error", "model_not_found",
		map[string]any{"provider_type": "invalid_request_error", "provider_code": "model_not_found", "http_status": 400.0}))
	t.Run("control", func(t *testing.T) {
		for k, want := range map[string]any{"Type": "invalid_request_error", "Code": "model_not_found", "Message": "upstream said no", "Status": 400.0} {
			if control[k] != want {
				t.Errorf("%s = %v, want %v; body %s", k, control[k], want, controlBody)
			}
		}
	})
	for _, cred := range rf2esCredentialURLs {
		t.Run(cred.name, func(t *testing.T) {
			body, got := rf2esAsyncJobError(t, rf2esLiteral(cred.url, cred.url,
				map[string]any{"provider_type": cred.url, "provider_code": cred.url, "http_status": 400.0}))
			if strings.Contains(body, "SYNTH") {
				t.Errorf("GET /v1/async body holds the credential: %s", body)
			}
			want := models.RedactCredentials(cred.url)
			if got["Type"] != want || got["Code"] != want {
				t.Errorf("Type/Code = %v/%v, want %q; body %s", got["Type"], got["Code"], want, body)
			}
			meta, _ := got["Metadata"].(map[string]any)
			if meta["provider_type"] != want || meta["provider_code"] != want || meta["http_status"] != 400.0 {
				t.Errorf("Metadata = %v, want provider_type/provider_code %q and http_status kept; body %s", got["Metadata"], want, body)
			}
			// Every field other than the redacted ones is the control's.
			for k, v := range control {
				switch k {
				case "Type", "Code", "Metadata":
					continue
				}
				if gv, ok := got[k]; !ok || !rf2esJSONEqual(t, gv, v) {
					t.Errorf("field %s = %v, want the control's %v", k, got[k], v)
				}
			}
			if len(got) != len(control) {
				t.Errorf("error has %d fields, want the control's %d: %v", len(got), len(control), got)
			}
		})
	}
}

func rf2esJSONEqual(t *testing.T, a, b any) bool {
	t.Helper()
	ja, err := json.Marshal(a)
	if err != nil {
		t.Fatal(err)
	}
	jb, err := json.Marshal(b)
	if err != nil {
		t.Fatal(err)
	}
	return string(ja) == string(jb)
}
