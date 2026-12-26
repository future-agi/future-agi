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
	long := `"` + strings.Repeat("a", n*40) + `"`
	for name, body := range map[string]string{
		"messages":   `{"messages":[{"role":1}` + rest + `]}`,
		"tools":      `{"tools":[{"type":1}` + rest + `]}`,
		"tool calls": `{"messages":[{"tool_calls":[{"id":7}]}` + rest + `]}`,
		"values": `{"messages":[{"content":` + long + `,"thinking_blocks":` + long + `,"annotations":` + long +
			`,"reasoning_details":` + long + `,"images":` + long + `}` + rest[:3*unreadRoom] + `,{"role":1}]}`,
	} {
		data := []byte(body)
		var before, after runtime.MemStats
		runtime.ReadMemStats(&before)
		err := json.Unmarshal(data, new(ChatCompletionRequest))
		runtime.ReadMemStats(&after)
		if err == nil {
			t.Errorf("%s: no error", name)
		}
		if got := after.TotalAlloc - before.TotalAlloc; got > n*20 {
			t.Errorf("%s: a list with a bad item takes %d bytes", name, got)
		}
	}
}

var countedReads int

// countedItem counts how often an item of a list is read.
type countedItem struct{}

func (*countedItem) UnmarshalJSON([]byte) error { countedReads++; return nil }

// A list is read once, and one with more than unreadRoom items twice.
func TestHowOftenAListIsRead(t *testing.T) {
	for n, most := range map[int]int{1: 1, unreadRoom: 1, unreadRoom + 1: 2} {
		countedReads = 0
		var list []countedItem
		if err := unmarshalList([]byte(`[`+strings.Repeat(`{},`, n-1)+`{}]`), &list, false); err != nil || len(list) != n {
			t.Fatalf("%d items, error %v; want %d", len(list), err, n)
		}
		if countedReads != n*most {
			t.Errorf("%d items are read %d times, want %d", n, countedReads, n*most)
		}
	}
	// Tool calls are not read more often when the messages are read twice, too.
	allocations := func(messages int) uint64 {
		call := `{"id":"c","type":"function","function":{"name":"f","arguments":"{}"}}`
		body := []byte(`{"messages":[` + strings.Repeat(`{},`, messages-1) + `{"tool_calls":[` + strings.Repeat(call+",", 20*unreadRoom-1) + call + `]}]}`)
		var before, after runtime.MemStats
		runtime.ReadMemStats(&before)
		if err := json.Unmarshal(body, new(ChatCompletionRequest)); err != nil {
			t.Fatal(err)
		}
		runtime.ReadMemStats(&after)
		return after.Mallocs - before.Mallocs
	}
	if once, twice := allocations(unreadRoom), allocations(unreadRoom+1); twice > once+once/10 {
		t.Errorf("%d allocations with one message more, %d without", twice, once)
	}
}

// The first reading of a long list gives the error that a short list gives,
// wherever the bad item is, and none for a field that is kept as it came.
func TestALongListHasTheErrorsOfAShortOne(t *testing.T) {
	bad := func(list string) string {
		var req ChatCompletionRequest
		if err := json.Unmarshal([]byte(`{"messages":[`+list+`]}`), &req); err != nil {
			return err.Error()
		}
		return ""
	}
	good := strings.Repeat(`{"role":"user","content":"a"},`, unreadRoom+1)
	for item, isError := range map[string]bool{
		`{"content":7}`: false, `{"content":{"text":[1]}}`: false, `{"content":[7,{"type":1,"text":{}}]}`: false, `{"annotations":7}`: false,
		`{"thinking_blocks":7}`: false, `{"reasoning_details":7}`: false, `{"images":7}`: false, `{"tool_calls":null}`: false, `{"tool_calls":[null]}`: false,
		`{"content":7,"role":1}`: true, `{"role":1}`: true, `{"name":1}`: true, `{"Role":1}`: true, `7`: true, `[]`: true, `{"function_call":7}`: true,
		`{"tool_calls":{}}`: true, `{"tool_calls":"a"}`: true, `{"tool_calls":[7]}`: true, `{"tool_calls":[{},{"id":7}]}`: true, `{"tool_calls":[{},7,{"id":7}]}`: true,
	} {
		want := bad(item)
		if (want != "") != isError {
			t.Errorf("%s: error %q, want one: %v", item, want, isError)
		}
		if first, last := bad(item+","+strings.TrimSuffix(good, ",")), bad(good+item); first != want || last != want {
			t.Errorf("%s: %q as the first item, %q as the last; want %q", item, first, last, want)
		}
	}
}
