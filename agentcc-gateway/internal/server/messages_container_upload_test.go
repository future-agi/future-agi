package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const wantContainerUploadMessage = "This /v1/messages route translates requests and cannot forward container_upload file references. Send the file as an inline document in a user message outside tool_result, or use native Anthropic passthrough with a key that can access the file."

const containerUploadBlock = `{"type":"container_upload","file_id":"file-abc"}`

const inlinePDFBlock = `{"type":"document","source":{"type":"base64","media_type":"application/pdf","data":"JVBERi0="}}`

// containerUploadTurns are the messages of requests with a container_upload block, by
// where it is.
var containerUploadTurns = []struct{ name, messages string }{
	{"alone", `[{"role":"user","content":[` + containerUploadBlock + `]}]`},
	{"beside a text", `[{"role":"user","content":[{"type":"text","text":"analyze"},` + containerUploadBlock + `]}]`},
	{"beside an image", `[{"role":"user","content":[{"type":"image","source":{"type":"base64","media_type":"image/png","data":"aW1hZ2U="}},` + containerUploadBlock + `]}]`},
	{"in an assistant turn", `[{"role":"user","content":"hello"},{"role":"assistant","content":[{"type":"text","text":"here"},` + containerUploadBlock + `]},{"role":"user","content":"go on"}]`},
	{"in a tool result", `[{"role":"assistant","content":[{"type":"tool_use","id":"call_1","name":"read","input":{}}]},{"role":"user","content":[{"type":"tool_result","tool_use_id":"call_1","content":[` + containerUploadBlock + `]}]}]`},
	{"in a tool result with a text", `[{"role":"assistant","content":[{"type":"tool_use","id":"call_1","name":"read","input":{}}]},{"role":"user","content":[{"type":"tool_result","tool_use_id":"call_1","content":[{"type":"text","text":"here"},` + containerUploadBlock + `]}]}]`},
}

func containerUploadBody(model string, stream bool, messages string) string {
	return fmt.Sprintf(`{"model":%q,"max_tokens":32,"stream":%v,"messages":%s}`, model, stream, messages)
}

func assertContainerUploadRefusal(t *testing.T, w *httptest.ResponseRecorder) {
	t.Helper()
	var got map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
		t.Fatalf("invalid error envelope: %v; body=%s", err, w.Body)
	}
	want := map[string]any{
		"type": "error",
		"error": map[string]any{
			"type":    "invalid_request_error",
			"code":    "unsupported_content",
			"message": wantContainerUploadMessage,
		},
	}
	if w.Code != http.StatusBadRequest || w.Header().Get("Content-Type") != "application/json" || !reflect.DeepEqual(got, want) {
		t.Errorf("status=%d content-type=%q body=%s, want a 400 with %v", w.Code, w.Header().Get("Content-Type"), w.Body, want)
	}
}

// The block is refused wherever it is, and a provider that speaks the Messages API still
// gets such a request as written. Its name in a text is no block, and an inline document
// is translated.
func TestContainerUploadClassification(t *testing.T) {
	for _, tc := range containerUploadTurns {
		t.Run(tc.name, func(t *testing.T) {
			body := []byte(containerUploadBody("org-model", false, tc.messages))
			err := messagesToolResultTranslationError(body)
			if err == nil || err.Status != http.StatusBadRequest || err.Type != models.ErrTypeInvalidRequest || err.Code != "unsupported_content" || err.Message != wantContainerUploadMessage {
				t.Errorf("refusal = %+v", err)
			}
			if !messagesNeedsPassThrough(body, nil) {
				t.Error("the request would be translated for a provider that speaks the Messages API")
			}
		})
	}
	for _, messages := range []string{
		`[{"role":"user","content":"container_upload"}]`,
		`[{"role":"user","content":[{"type":"text","text":"container_upload"}]}]`,
		`[{"role":"user","content":[{"type":"tool_result","tool_use_id":"call_1","content":"container_upload"}]}]`,
		`[{"role":"user","content":[` + inlinePDFBlock + `]}]`,
	} {
		if err := messagesToolResultTranslationError([]byte(containerUploadBody("org-model", false, messages))); err != nil {
			t.Errorf("%s: refused with %v", messages, err)
		}
	}
}

// Other content that is refused keeps its code beside the block, in either order. Only
// the general code of a tool result with a container_upload block changes.
func TestContainerUploadKeepsOtherRefusals(t *testing.T) {
	const (
		media   = "messages_tool_result_media_unsupported"
		general = "messages_routing_translation_unsupported"
		upload  = "unsupported_content"

		audio   = `{"type":"audio","source":{"type":"base64","media_type":"audio/wav","data":"YXVkaW8="}}`
		video   = `{"type":"video","source":{"type":"url","url":"https://example.invalid/video.mp4"}}`
		toolUse = `{"type":"tool_use","id":"nested","name":"read","input":{}}`
		search  = `{"type":"search_result","source":"https://example.invalid","title":"T","content":[{"type":"text","text":"found"}]}`
	)
	result := func(blocks string) string {
		return `{"type":"tool_result","tool_use_id":"call_1","content":[` + blocks + `]}`
	}
	for _, tc := range []struct{ name, first, second, code string }{
		{"document in the same result", result(inlinePDFBlock + "," + containerUploadBlock), result(containerUploadBlock + "," + inlinePDFBlock), media},
		{"audio in the same result", result(audio + "," + containerUploadBlock), result(containerUploadBlock + "," + audio), media},
		{"video in the same result", result(video + "," + containerUploadBlock), result(containerUploadBlock + "," + video), media},
		{"document in a result beside it", result(inlinePDFBlock) + "," + containerUploadBlock, containerUploadBlock + "," + result(inlinePDFBlock), media},
		{"tool_use in a result beside it", result(toolUse) + "," + containerUploadBlock, containerUploadBlock + "," + result(toolUse), general},
		{"search_result beside it", search + "," + containerUploadBlock, containerUploadBlock + "," + search, "messages_document_unsupported"},
		{"tool_use in the same result", result(toolUse + "," + containerUploadBlock), result(containerUploadBlock + "," + toolUse), upload},
	} {
		for _, content := range []string{tc.first, tc.second} {
			body := containerUploadBody("org-model", false, `[{"role":"user","content":[`+content+`]}]`)
			if err := messagesToolResultTranslationError([]byte(body)); err == nil || err.Status != http.StatusBadRequest || err.Code != tc.code {
				t.Errorf("%s: %s: refusal = %+v, want code %s", tc.name, content, err, tc.code)
			}
		}
	}
	// The same over turns: the block comes first, and the later refusal stands.
	for later, code := range map[string]string{result(inlinePDFBlock): media, search: "messages_document_unsupported"} {
		body := containerUploadBody("org-model", false, `[{"role":"user","content":[`+containerUploadBlock+`]},{"role":"user","content":[`+later+`]}]`)
		if err := messagesToolResultTranslationError([]byte(body)); err == nil || err.Code != code {
			t.Errorf("%s in a later turn: refusal = %+v, want code %s", later, err, code)
		}
	}
}

// Every translated route refuses it, before any attempt or credit hold.
func TestContainerUploadAllCanonicalRoutes(t *testing.T) {
	for _, route := range []string{"credit_direct", "byok_direct", "byok_model_fallback", "byok_credit_fallback"} {
		for _, stream := range []bool{false, true} {
			for _, tc := range containerUploadTurns {
				t.Run(fmt.Sprintf("%s/stream=%v/%s", route, stream, tc.name), func(t *testing.T) {
					g, model := messagesToolResultRoute(t, route)
					before := g.account(t, "org-m")
					var attempts, reservations atomic.Int32
					g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
						switch hook {
						case hookBeginAttempt:
							attempts.Add(1)
						case hookReserveAdd:
							reservations.Add(1)
						}
					}
					assertContainerUploadRefusal(t, postMessages(t, g.srv, "/v1/messages", managedOrgKey, containerUploadBody(model, stream, tc.messages)))
					if g.operator.calls() != 0 || g.managed.calls() != 0 || attempts.Load() != 0 || reservations.Load() != 0 {
						t.Errorf("refused request executed: byok=%d credit=%d attempts=%d reservations=%d", g.operator.calls(), g.managed.calls(), attempts.Load(), reservations.Load())
					}
					if after := g.account(t, "org-m"); !reflect.DeepEqual(before, after) || len(g.outbox("org-m")) != 0 {
						t.Errorf("refused request moved credits: before=%+v after=%+v settlements=%v", before, after, g.outbox("org-m"))
					}
				})
			}
		}
	}
}

// containerUploadGateway is a gateway with one provider of that format, the model it
// serves, and the requests the provider has been sent.
func containerUploadGateway(t *testing.T, format string) (srv *Server, model string, sent func() []capturedUpstreamReq) {
	t.Helper()
	var base string
	if format == "openai" {
		up := newOpenAITestUpstream(t, nil)
		model, base, sent = "gpt-4o", up.srv.URL+"/v1", up.snapshot
	} else {
		up := newGemini3TestUpstream(t, nil)
		model, base, sent = "gemini-3.8-flash", up.srv.URL, up.snapshot
	}
	off := false
	srv = newGemini3GatewayServer(t, func(cfg *config.Config) {
		cfg.Providers[format] = config.ProviderConfig{BaseURL: base, APIKey: "test-key", APIFormat: format, Models: []string{model}, AutoDiscover: &off}
	})
	return srv, model, sent
}

// assertInlinePDFSent checks an answered request and the one call that carried its PDF.
func assertInlinePDFSent(t *testing.T, w *httptest.ResponseRecorder, reqs []capturedUpstreamReq) {
	t.Helper()
	if w.Code != http.StatusOK || len(reqs) != 1 {
		t.Fatalf("inline PDF: status=%d calls=%d body=%s", w.Code, len(reqs), w.Body)
	}
	got, err := json.Marshal(reqs[0].Body)
	if err != nil || !strings.Contains(string(got), "application/pdf") || !strings.Contains(string(got), "JVBERi0=") {
		t.Errorf("inline PDF was not sent: %s (%v)", got, err)
	}
	if drops := w.Header().Get("x-agentcc-translation-drops"); strings.Contains(drops, "document_unsupported") {
		t.Errorf("the answer says the PDF was left out: %q", drops)
	}
}

// OpenAI and Gemini are sent no request with the block, and an inline PDF as before.
func TestContainerUploadToOpenAIAndGemini(t *testing.T) {
	const pdf = `[{"role":"user","content":[{"type":"text","text":"analyze"},` + inlinePDFBlock + `]}]`
	for _, format := range []string{"openai", "gemini"} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%v", format, stream), func(t *testing.T) {
				srv, model, sent := containerUploadGateway(t, format)
				for _, tc := range containerUploadTurns {
					assertContainerUploadRefusal(t, g3PostMessages(srv, containerUploadBody(model, stream, tc.messages), nil))
					if n := len(sent()); n != 0 {
						t.Fatalf("%s: %d requests were sent, want none", tc.name, n)
					}
				}
				w := g3PostMessages(srv, containerUploadBody(model, stream, pdf), nil)
				assertInlinePDFSent(t, w, sent())
			})
		}
	}
}

// What the refusal says to do works. An assistant turn has no form for a document, so a
// file that was in one goes into a user message, and the provider gets it there.
func TestContainerUploadRecovery(t *testing.T) {
	const conversation = `[{"role":"user","content":"hello"},{"role":"assistant","content":[{"type":"text","text":"here"}%s]},{"role":"user","content":[%s{"type":"text","text":"go on"}]}]`
	for _, format := range []string{"openai", "gemini"} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%v", format, stream), func(t *testing.T) {
				srv, model, sent := containerUploadGateway(t, format)
				refused := fmt.Sprintf(conversation, ","+containerUploadBlock, "")
				assertContainerUploadRefusal(t, g3PostMessages(srv, containerUploadBody(model, stream, refused), nil))
				if n := len(sent()); n != 0 {
					t.Fatalf("%d requests were sent, want none", n)
				}
				moved := fmt.Sprintf(conversation, "", inlinePDFBlock+",")
				w := g3PostMessages(srv, containerUploadBody(model, stream, moved), nil)
				assertInlinePDFSent(t, w, sent())
			})
		}
	}
}

// Anthropic reads the block itself. The request goes out as written, with a chain of
// models configured too. The first host answers here, so no fallback runs.
func TestContainerUploadGoesToAnthropicAsWritten(t *testing.T) {
	for _, routing := range []string{``, `"model_fallbacks":{"org-model":["gpt-other","org-model-2"]}`} {
		for _, stream := range []bool{false, true} {
			for _, tc := range containerUploadTurns {
				t.Run(fmt.Sprintf("chain=%v/stream=%v/%s", routing != "", stream, tc.name), func(t *testing.T) {
					host := startMessagesHost(t, func(model string, _ int, stream bool) (int, string) {
						return http.StatusOK, chainAnswer(model, stream)
					})
					other := r7StartUpstream(t, nil)
					srv := chainGateway(t, host, host, other, routing)
					body := containerUploadBody("org-model", stream, tc.messages)
					w := postMessages(t, srv, "/v1/messages", r7CustA, body)
					bodies, _, _, _ := host.calls()
					if w.Code != http.StatusOK || len(bodies) != 1 || other.count() != 0 {
						t.Fatalf("status=%d calls=%d other=%d body=%s", w.Code, len(bodies), other.count(), w.Body)
					}
					if bodies[0] != body {
						t.Errorf("sent\n%s\nwant\n%s", bodies[0], body)
					}
				})
			}
		}
	}
}
