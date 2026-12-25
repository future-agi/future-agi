package models

import (
	"encoding/json"
	"strings"
	"testing"
)

// A list of a request gets its size once: it has no room for more, which a list
// that grew while it was read has.
func TestDecodedListsHaveTheirOwnSize(t *testing.T) {
	const n = 1000
	list := func(item string) string { return " [ " + strings.Repeat(item+" , ", n-1) + item + " ] " }
	body := `{"model":"m","messages":` + list(`{"role":"user","content":"a [\"b\", {c}] \\"}`) + `,"tools":` + list(`{"type":"function","function":{"name":"f"}}`) + `}`
	var req ChatCompletionRequest
	if err := json.Unmarshal([]byte(body), &req); err != nil {
		t.Fatal(err)
	}
	if len(req.Messages) != n || cap(req.Messages) != n || len(req.Tools) != n || cap(req.Tools) != n {
		t.Errorf("messages %d of %d, tools %d of %d; want %d", len(req.Messages), cap(req.Messages), len(req.Tools), cap(req.Tools), n)
	}
	body = `{"model":"m","messages":[{"role":"assistant","tool_calls":` + list(`{"id":"c","type":"function","function":{"name":"f","arguments":"{}"}}`) + `}]}`
	req = ChatCompletionRequest{}
	if err := json.Unmarshal([]byte(body), &req); err != nil {
		t.Fatal(err)
	}
	if calls := req.Messages[0].ToolCalls; len(calls) != n || cap(calls) != n {
		t.Errorf("tool calls %d of %d; want %d", len(calls), cap(calls), n)
	}
}

func TestCountJSONItems(t *testing.T) {
	for data, want := range map[string]int{
		`[]`: 0, ` [ ] `: 0, `null`: 0, `{"a":[1]}`: 0, `"[1,2]"`: 0, ``: 0,
		`[1]`: 1, `[ null , "a,]\"" , {"b":[1,2]} , [[],[3]] ]`: 4, `[1,2,3]`: 3,
	} {
		if got := countJSONItems([]byte(data)); got != want {
			t.Errorf("%s: %d, want %d", data, got, want)
		}
	}
}
