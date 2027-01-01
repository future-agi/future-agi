package gemini

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// fileIDRequest is a chat request with the given messages.
func fileIDRequest(t *testing.T, model, messages string) *models.ChatCompletionRequest {
	t.Helper()
	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(`{"model":"`+model+`","messages":[`+messages+`]}`), &req); err != nil {
		t.Fatal(err)
	}
	return &req
}

// checkFileIDRefusal checks that err tells the caller what to send instead, and does
// not repeat the id.
func checkFileIDRefusal(t *testing.T, id string, err error) {
	t.Helper()
	var refusal *models.APIError
	if !errors.As(err, &refusal) {
		t.Fatalf("error = %v, want a refusal", err)
	}
	if refusal.Status != http.StatusBadRequest || refusal.Code != "unsupported_content" || refusal.Type != models.ErrTypeInvalidRequest {
		t.Errorf("refusal = %d %q %q, want 400 unsupported_content", refusal.Status, refusal.Type, refusal.Code)
	}
	if !strings.Contains(refusal.Message, "send file_data or file_url instead") || strings.Contains(refusal.Message, id) {
		t.Errorf("message = %q", refusal.Message)
	}
}

// An id of the caller's OpenAI account is no address that Gemini can load. The request
// is refused before anything is sent, wherever the file stands in it.
func TestOpaqueFileIDIsRefused(t *testing.T) {
	var sent atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		sent.Add(1)
		w.WriteHeader(http.StatusTeapot)
	}))
	defer upstream.Close()
	p := newTestProvider(t, upstream.URL)
	defer p.Close()

	const (
		ask    = `{"role":"user","content":"read it"}`
		text   = `{"type":"text","text":"here"}`
		calls  = `"tool_calls":[{"id":"call_1","type":"function","function":{"name":"read","arguments":"{}"}}]`
		result = ask + `,{"role":"assistant",` + calls + `},{"role":"tool","tool_call_id":"call_1","content":[` + text + `,`
	)
	for _, tc := range []struct{ id, data string }{
		{"file-abc", ""},
		{"file-123", ""},
		{"ftp://example.com/a.pdf", ""},
		{"file:///etc/passwd", ""},
		{"gs://", ""},
		{"gs://bucket", ""},
		{"gs://bucket/", ""},
		{"gs:///a.pdf", ""},
		{"gs://A-bucket/a.pdf", ""},
		{"gs://bucket/a.pdf ", ""},
		// The file_data is none that can be sent.
		{"file-abc", "JVBERi0x"},
		{"file-abc", "data:application/pdf"},
		{"file-abc", "data:application/pdf;base64,"},
		{"file-abc", "data:application/pdf;base64,***"},
		{"file-abc", "data:application/pdf;base64,abc"},
		{"file-abc", "data:;base64,JVBERi0x"},
		{"file-abc", "https:///a.pdf"},
	} {
		file := `{"type":"file","file":{"file_id":"` + tc.id + `","file_data":"` + tc.data + `"}}`
		for name, to := range map[string]struct{ model, messages string }{
			"alone":                               {"gemini-2.5-flash", `{"role":"user","content":[` + file + `]}`},
			"beside a text":                       {"gemini-2.5-flash", `{"role":"user","content":[` + text + `,` + file + `]}`},
			"in the leading system message":       {"gemini-2.5-flash", `{"role":"system","content":[` + text + `,` + file + `]},` + ask},
			"in the leading developer message":    {"gemini-2.5-flash", `{"role":"developer","content":[` + text + `,` + file + `]},` + ask},
			"in a later system message":           {"gemini-2.5-flash", ask + `,{"role":"system","content":[` + text + `,` + file + `]}`},
			"in a later developer message":        {"gemini-2.5-flash", ask + `,{"role":"developer","content":[` + text + `,` + file + `]}`},
			"in an assistant message":             {"gemini-2.5-flash", ask + `,{"role":"assistant","content":[` + text + `,` + file + `]},` + ask},
			"in an assistant message with a call": {"gemini-2.5-flash", ask + `,{"role":"assistant","content":[` + text + `,` + file + `],` + calls + `},{"role":"tool","tool_call_id":"call_1","content":"done"}`},
			"in a tool result, Gemini 2.5":        {"gemini-2.5-flash", result + file + `]}`},
			"in a tool result, Gemini 3":          {"gemini-3.8-flash", result + file + `]}`},
		} {
			t.Run(name+" "+tc.id+" "+tc.data, func(t *testing.T) {
				_, err := p.ChatCompletion(context.Background(), fileIDRequest(t, to.model, to.messages))
				checkFileIDRefusal(t, tc.id, err)

				// The form without the files of tool results is no way around it.
				req := fileIDRequest(t, to.model, to.messages)
				req.AsBefore = true
				_, err = p.ChatCompletion(context.Background(), req)
				checkFileIDRefusal(t, tc.id, err)

				req = fileIDRequest(t, to.model, to.messages)
				req.Stream = true
				chunks, errs := p.StreamChatCompletion(context.Background(), req)
				for range chunks {
					t.Error("the stream has a chunk")
				}
				checkFileIDRefusal(t, tc.id, <-errs)
			})
		}
	}
	if n := sent.Load(); n != 0 {
		t.Errorf("%d requests were sent, want none", n)
	}
}

// Only the text of these messages is sent, as before. A file that is no opaque id is no
// reason to refuse them.
func TestReadableFileInATextOnlyMessageIsNoRefusal(t *testing.T) {
	const content = `"content":[{"type":"text","text":"here"},{"type":"file","file":{"file_id":"gs://bucket/a.pdf"}},{"type":"file","file":{"file_id":"file-abc","file_data":"data:application/pdf;base64,JVBERi0x"}}]`
	gr, _, err := translateRequest(fileIDRequest(t, "gemini-2.5-flash", `{"role":"system",`+content+`},{"role":"user","content":"read it"},{"role":"assistant",`+content+`,"tool_calls":[{"id":"call_1","type":"function","function":{"name":"read","arguments":"{}"}}]}`))
	if err != nil {
		t.Fatal(err)
	}
	if gr.SystemInstruction == nil || len(gr.SystemInstruction.Parts) != 1 || gr.SystemInstruction.Parts[0].Text != "here" {
		t.Errorf("system instruction = %+v, want its text", gr.SystemInstruction)
	}
	if len(gr.Contents) != 2 {
		t.Fatalf("contents = %+v, want two", gr.Contents)
	}
	if parts := gr.Contents[1].Parts; len(parts) != 2 || parts[0].Text != "here" || parts[1].FunctionCall == nil {
		t.Errorf("parts = %+v, want the text and the call", parts)
	}
}

// A file in Google Cloud Storage reaches Gemini from a tool result, too: in the result
// itself, or in the message after it for a model that takes none there.
func TestCloudStorageFileInAToolResultIsSent(t *testing.T) {
	for _, model := range []string{"gemini-2.5-flash", "gemini-3.8-flash"} {
		t.Run(model, func(t *testing.T) {
			gr, _, err := translateRequest(fileIDRequest(t, model, `{"role":"user","content":"read it"},{"role":"assistant","tool_calls":[{"id":"call_1","type":"function","function":{"name":"read","arguments":"{}"}}]},{"role":"tool","tool_call_id":"call_1","content":[{"type":"file","file":{"file_id":"gs://bucket/a.pdf","format":"application/pdf"}}]}`))
			if err != nil {
				t.Fatal(err)
			}
			got, err := json.Marshal(gr.Contents)
			if err != nil || !strings.Contains(string(got), `{"fileData":{"mimeType":"application/pdf","fileUri":"gs://bucket/a.pdf"}}`) {
				t.Errorf("%v\n%s, want the file in it", err, got)
			}
		})
	}
}

func TestGeminiFileURI(t *testing.T) {
	for id, want := range map[string]string{
		"https://example.com/a.pdf":   "https://example.com/a.pdf",
		" http://example.com/a.pdf ":  "http://example.com/a.pdf",
		"gs://bucket/path/to/a.pdf":   "gs://bucket/path/to/a.pdf",
		"GS://my-bucket_1.test/a.pdf": "GS://my-bucket_1.test/a.pdf",
		// The name of an object is no path of a web address: it stands as it is.
		"gs://bucket/100% of #1?.pdf": "gs://bucket/100% of #1?.pdf",

		"":                          "",
		"file-abc":                  "",
		"gs:bucket/a.pdf":           "",
		"gs://":                     "",
		"gs://bucket":               "",
		"gs://bucket/":              "",
		"gs://bucket/ ":             "",
		"gs:///a.pdf":               "",
		"gs://my bucket/a.pdf":      "",
		"gs://user@bucket/a.pdf":    "",
		"gs://bucket:80/a.pdf":      "",
		"gs://bucket/a\nb.pdf":      "",
		"ftp://example.com/a.pdf":   "",
		"file:///etc/passwd":        "",
		"x gs://bucket/a.pdf":       "",
		"https:///no-host/file.pdf": "",
	} {
		if got := geminiFileURI(id); got != want {
			t.Errorf("geminiFileURI(%q) = %q, want %q", id, got, want)
		}
	}
}

// The names are those that Google Cloud Storage allows, and the address is sent as it
// stands or not at all.
func TestCloudStorageNames(t *testing.T) {
	label := strings.Repeat("a", 63)
	dotted := label + "." + label + "." + label + "." // 192 characters
	for _, uri := range []string{
		"gs://my-bucket/a.pdf",
		"gs://my_bucket.example.com/dir/a%20#1?x=1.pdf",
		"GS://my-bucket/a.pdf",
		"gs://abc/o",
		"gs://1-2/o",
		"gs://" + label + "/o",
		"gs://" + dotted + strings.Repeat("a", 30) + "/o",
		"gs://192.168.5.4.example/o",
		"gs://my-goo-bucket/o",
		"gs://my-bucket//a",
		"gs://my-bucket/...",
		"gs://my-bucket/dir/.well-known/acme-challenge/a",
		"gs://my-bucket/r\u00e9sum\u00e9 1.pdf",
		"gs://my-bucket/" + strings.Repeat("a", 1024),
	} {
		if got := geminiFileURI(uri); got != uri {
			t.Errorf("geminiFileURI(%q) = %q, want it as it stands", uri, got)
		}
	}
	for _, uri := range []string{
		// The length of the bucket's name.
		"gs://ab/o",
		"gs://" + label + "a/o",
		"gs://" + dotted + strings.Repeat("a", 31) + "/o",
		"gs://" + label + "a.example/o",
		// Its characters, and the ones at its ends.
		"gs://A-bucket/o",
		"gs://my-Bucket/o",
		"gs://b\u00fccket/o",
		"gs://-bucket/o",
		"gs://_bucket/o",
		"gs://.bucket/o",
		"gs://bucket-/o",
		"gs://bucket_/o",
		"gs://bucket./o",
		"gs://a..b/o",
		// An IP address, and the reserved names.
		"gs://192.168.5.4/o",
		"gs://goog-test/o",
		"gs://my-google-bucket/o",
		"gs://my-g00gle-bucket/o",
		// Space around the address, which is not cut off.
		" gs://my-bucket/o",
		"\ngs://my-bucket/o",
		"gs://my-bucket/o ",
		"gs://my-bucket/o\n",
		"gs://my-bucket/o\r",
		"gs://my-bucket/o\t",
		// The object's name.
		"gs://my-bucket/a\nb",
		"gs://my-bucket/a\rb",
		"gs://my-bucket/a\x00b",
		"gs://my-bucket/a\x7fb",
		"gs://my-bucket/a\xffb",
		"gs://my-bucket/.",
		"gs://my-bucket/..",
		"gs://my-bucket/.well-known/acme-challenge/a",
		"gs://my-bucket/" + strings.Repeat("a", 1025),
	} {
		if got := geminiFileURI(uri); got != "" {
			t.Errorf("geminiFileURI(%q) = %q, want none", uri, got)
		}
	}
}

func TestGeminiInlineFilePart(t *testing.T) {
	const pdf = "data:application/pdf;base64,"
	for _, data := range []string{
		pdf + "JVBERi0x",
		pdf + "JVBERi0=",
		pdf + "JVBERg==",
		pdf + "JVBE\r\nRi0x\r\n", // broken into lines, as in MIME
		"data:image/svg+xml;base64,JVBERi0x",
		"data:application/vnd.openxmlformats-officedocument.wordprocessingml.document;base64,UEsD",
		"data:Application/PDF;base64,JVBERi0x",
	} {
		mediaType, payload, _ := strings.Cut(strings.TrimPrefix(data, "data:"), ";base64,")
		part := geminiInlineFilePart(data)
		if part == nil || part.InlineData == nil || part.InlineData.MimeType != mediaType || part.InlineData.Data != payload {
			t.Errorf("geminiInlineFilePart(%q) = %+v, want it as it stands", data, part)
		}
	}
	if part := geminiInlineFilePart("https://example.com/a.pdf"); part == nil || part.FileData == nil || part.FileData.FileURI != "https://example.com/a.pdf" {
		t.Errorf("a web address gives %+v, want it as it stands", part)
	}
	for _, data := range []string{
		"",
		"JVBERi0x",
		"data:",
		"data:application/pdf",
		"data:application/pdf,JVBERi0x",
		"data:application/pdf;JVBERi0x",
		pdf,
		pdf + "***",
		pdf + "abc",
		pdf + "JVBERg=",
		pdf + "JVBERg",
		pdf + "=",
		pdf + "\n",
		pdf + "JVBE Ri0x",
		pdf + "JVBERi0=JVBERi0x",
		pdf + strings.Repeat("A", 1023) + "=JVBERi0x", // the padding ends a block of the decoder
		"data:;base64,JVBERi0x",
		"data: ;base64,JVBERi0x",
		"data:pdf;base64,JVBERi0x",
		"data:application/;base64,JVBERi0x",
		"data:/pdf;base64,JVBERi0x",
		"data: application/pdf;base64,JVBERi0x",
		"data:application/pdf ;base64,JVBERi0x",
		"data:application/p df;base64,JVBERi0x",
		"https:///a.pdf",
		"ftp://example.com/a.pdf",
	} {
		if part := geminiInlineFilePart(data); part != nil {
			t.Errorf("geminiInlineFilePart(%q) = %+v, want none", data, part)
		}
	}
}

// With no OpenAI id beside it, a data URI that is not well-formed goes to Gemini as
// before, which refuses it: the file does not go missing without a word.
func TestMalformedFileDataWithoutAnOpaqueFileIDIsLeftToGemini(t *testing.T) {
	for _, file := range []string{
		`{"file_data":"data:application/pdf;base64,***"}`,
		`{"file_data":"data:application/pdf;base64,***","file_id":"https://example.com/a.pdf"}`,
		`{"file_data":"data:application/pdf;base64,***","file_id":"gs://my-bucket/a.pdf"}`,
		`{"file_data":"data:application/pdf;base64,***","file_url":"https://example.com/a.pdf"}`,
	} {
		parts, err := translateVisionContent(json.RawMessage(`[{"type":"file","file":` + file + `}]`))
		if err != nil || len(parts) != 1 || parts[0].InlineData == nil || parts[0].InlineData.Data != "***" {
			t.Errorf("%s: %+v, %v, want its data", file, parts, err)
		}
	}
}

// What Gemini can be sent goes out as before, also beside an id that it cannot read.
func TestFileWithReadableContentIsSent(t *testing.T) {
	for _, tc := range []struct{ name, file, want string }{
		{"file_id with an address", `{"file_id":"https://example.com/video.mp4","format":"video/mp4"}`, `[{"fileData":{"mimeType":"video/mp4","fileUri":"https://example.com/video.mp4"}}]`},
		{"file_id with an address and no format", `{"file_id":"https://example.com/video.mp4"}`, `[{"fileData":{"mimeType":"application/octet-stream","fileUri":"https://example.com/video.mp4"}}]`},
		{"file_id in Cloud Storage", `{"file_id":"gs://bucket/a.pdf","format":"application/pdf"}`, `[{"fileData":{"mimeType":"application/pdf","fileUri":"gs://bucket/a.pdf"}}]`},
		{"file_id in Cloud Storage and no format", `{"file_id":"gs://bucket/path/to/a.pdf"}`, `[{"fileData":{"mimeType":"application/octet-stream","fileUri":"gs://bucket/path/to/a.pdf"}}]`},
		{"file_data", `{"file_data":"data:application/pdf;base64,JVBERi0x"}`, `[{"inlineData":{"mimeType":"application/pdf","data":"JVBERi0x"}}]`},
		{"file_url", `{"file_url":"https://example.com/a.pdf"}`, `[{"fileData":{"mimeType":"application/pdf","fileUri":"https://example.com/a.pdf"}}]`},
		{"file_data beside an opaque file_id", `{"file_data":"data:application/pdf;base64,JVBERi0x","file_id":"file-abc"}`, `[{"inlineData":{"mimeType":"application/pdf","data":"JVBERi0x"}}]`},
		{"file_url beside an opaque file_id", `{"file_url":"https://example.com/a.pdf","file_id":"file-abc"}`, `[{"fileData":{"mimeType":"application/pdf","fileUri":"https://example.com/a.pdf"}}]`},
		{"file_url beside an opaque file_id and unusable file_data", `{"file_url":"https://example.com/a.pdf","file_id":"file-abc","file_data":"data:application/pdf;base64,***"}`, `[{"fileData":{"mimeType":"application/pdf","fileUri":"https://example.com/a.pdf"}}]`},
		{"file_data with an address beside an opaque file_id", `{"file_data":"https://example.com/a.png","file_id":"file-abc"}`, `[{"fileData":{"mimeType":"image/png","fileUri":"https://example.com/a.png"}}]`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			gr, _, err := translateRequest(fileIDRequest(t, "gemini-2.5-flash", `{"role":"user","content":[{"type":"file","file":`+tc.file+`}]}`))
			if err != nil {
				t.Fatal(err)
			}
			if len(gr.Contents) != 1 {
				t.Fatalf("contents = %+v, want one", gr.Contents)
			}
			got, err := json.Marshal(gr.Contents[0].Parts)
			if err != nil || string(got) != tc.want {
				t.Errorf("%v\n%s, want\n%s", err, got, tc.want)
			}
		})
	}
}
