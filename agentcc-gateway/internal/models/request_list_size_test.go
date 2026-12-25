package models

import (
	"encoding/json"
	"runtime"
	"strings"
	"testing"
)

// A list of a request gets its size once: it has no room for more, which a list
// that grew while it was read has.
func TestDecodedListsHaveTheirOwnSize(t *testing.T) {
	const n = 2 * unreadRoom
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
		`[{}]`: 1, `[ null , {"a":",]\""} , {"b":[1,2]} , {"c":[[],[3]]} ]`: 4, `[{},{},{}]`: 3,
		// An item that cannot be read ends the list: there is no room for the rest.
		`["",""]`: 0, `[1,{}]`: 0, `[{},[],{}]`: 1, `[null,true]`: 1,
	} {
		if got := countJSONItems([]byte(data)); got != want {
			t.Errorf("%s: %d, want %d", data, got, want)
		}
	}
}

// A request that ends in an error at an early item does not take the memory of
// the items after it.
func TestABadItemTakesNoRoomForTheOthers(t *testing.T) {
	const n = 50 * unreadRoom
	rest := strings.Repeat(`,{}`, n)
	for name, body := range map[string]string{
		"messages": `{"messages":[{"role":1}` + rest + `]}`,
		"tools":    `{"tools":[{"type":1}` + rest + `]}`,
	} {
		var before, after runtime.MemStats
		runtime.ReadMemStats(&before)
		err := json.Unmarshal([]byte(body), new(ChatCompletionRequest))
		runtime.ReadMemStats(&after)
		if err == nil {
			t.Errorf("%s: no error", name)
		}
		if got := after.TotalAlloc - before.TotalAlloc; got > n*20 {
			t.Errorf("%s: %d items after the bad one take %d bytes", name, n, got)
		}
	}
}
