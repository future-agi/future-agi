package requestview

import (
	"context"
	"encoding/json"
	"runtime"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func list(item string, n int) string { return "[" + strings.Repeat(item+",", n-1) + item + "]" }

// The lists of a view get their size once, without room for a text that is
// empty.
func TestFieldsListsHaveTheirOwnSize(t *testing.T) {
	const n = 1000
	for item, want := range map[string]int{`"a"`: n, `"a",""`: n, `""`: 0, `null`: 0} {
		v := Embedding(&models.EmbeddingRequest{Model: "e", Input: json.RawMessage(list(item, n))})
		req, reason := v.ChatRequest(context.Background())
		if reason != "" || len(req.Messages) != want || cap(req.Messages) != want || cap(v.owner) != want || cap(v.sent) != want {
			t.Errorf("%s: %q, messages %d of %d, owner %d, sent %d; want %d", item, reason, len(req.Messages), cap(req.Messages), cap(v.owner), cap(v.sent), want)
		}
		if want == 0 && req.Messages != nil {
			t.Errorf("%s: an empty list, want none", item)
		}
	}
}

// Each item that givesMessage counts gives a message, and an input takes no room
// for items that give none, or that come after an error.
func TestResponsesHasRoomOnlyForItemsThatGiveAMessage(t *testing.T) {
	const sure, none, stop = "sure", "none", "stop"
	for item, want := range map[string]string{
		`{"role":"user","content":"a"}`:                   sure,
		`{"type":"message","content":"a"}`:                sure,
		`{"type":null,"role":null,"content":"<"}`:         sure,
		`{"type":"function_call"}`:                        sure,
		`{"type":"custom_tool_call","input":7}`:           sure,
		`{"type":"local_shell_call"}`:                     sure,
		`{"type":"shell_call","action":{"a":[1]}}`:        sure,
		`{"type":"apply_patch_call"}`:                     sure,
		`{"type":"code_interpreter_call"}`:                sure,
		`{"type":"function_call_output","output":"a"}`:    sure,
		`{"type":"custom_tool_call_output","output":"a"}`: sure,
		`{"type":"local_shell_call_output","output":"a"}`: sure,
		`{"type":"shell_call_output","output":"a"}`:       sure,
		`{"type":"apply_patch_call_output","output":"a"}`: sure,

		`{}`:                                       none,
		`{"type":"x"}`:                             none,
		`{"type":""}`:                              none,
		`{"text":""}`:                              none,
		`{"type":"reasoning","summary":[]}`:        none,
		`{"type":"item_reference","id":"a"}`:       none,
		`{"role":"user"}`:                          none,
		`{"role":"user","content":""}`:             none,
		`{"role":"user","content":null}`:           none,
		`{"type":"message"}`:                       none,
		`{"type":"function_call_output"}`:          none,
		`{"type":"shell_call_output","output":""}`: none,

		`""`: stop, `1`: stop, `null`: stop, `[]`: stop, `true`: stop,
		`{"type":1}`:                                  stop,
		`{"role":1,"content":"a"}`:                    stop,
		`{"role":"user","content":1}`:                 stop,
		`{"role":"user","content":[1]}`:               stop,
		`{"type":"function_call_output","output":{}}`: stop,
		`{"type":"mcp_call","output":1}`:              stop,
	} {
		gives, readable := givesMessage(json.RawMessage(item))
		if gives != (want == sure) || readable != (want != stop) {
			t.Errorf("%s: gives %v, readable %v; want %s", item, gives, readable, want)
		}
		req, reason := Responses([]byte(`{"input":[` + item + `]}`)).ChatRequest(context.Background())
		if want == stop {
			if req != nil || reason == "" {
				t.Errorf("%s: no error", item)
			}
		} else if reason != "" || len(req.Messages) != map[string]int{sure: 1, none: 0}[want] {
			t.Errorf("%s: %d messages, %q; want %s", item, len(req.Messages), reason, want)
		}
	}
	// Room for the messages, and no more.
	const n = 1000
	text := `{"role":"user","content":"a"}`
	v := Responses([]byte(`{"input":` + list(text+`,{"type":"reasoning"}`, n) + `}`))
	req, _ := v.ChatRequest(context.Background())
	if c := v.chat; len(req.Messages) != n || cap(req.Messages) > n+n/10 || cap(c.texts) > n+n/10 || cap(c.seps) > n+n/10 || cap(c.read) > n+n/10 || cap(c.calls) > n+n/10 {
		t.Errorf("%d messages in %d, texts %d, seps %d, read %d, calls %d", len(req.Messages), cap(req.Messages), cap(c.texts), cap(c.seps), cap(c.read), cap(c.calls))
	}
	// An error in the first item takes no room for the others.
	body := []byte(`{"input":[{"role":1},` + list(text, 50*n)[1:] + `}`)
	d := newDoc(context.Background(), body)
	var before, after runtime.MemStats
	runtime.ReadMemStats(&before)
	_, err := readResponses(d)
	runtime.ReadMemStats(&after)
	if got := after.TotalAlloc - before.TotalAlloc; err == nil || got > 50*n*100 {
		t.Errorf("error %v, %d bytes for %d items after it", err, got, 50*n)
	}
}
