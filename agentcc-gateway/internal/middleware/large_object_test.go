package middleware

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// manyFields are n fields of an object, as JSON text without its brackets.
func manyFields(n int, value string) string {
	fields := make([]string, n)
	for i := range fields {
		fields[i] = fmt.Sprintf("%q:%s", fmt.Sprintf("field_%d", i), value)
	}
	return strings.Join(fields, ",")
}

func TestTheKeysOfALargeObjectCostMore(t *testing.T) {
	const more = 500
	large, full := manyFields(manyKeys+more, `1`), manyFields(manyKeys, `1`)
	for name, c := range map[string]struct {
		route, body string
		want        int64
	}{
		"the request itself":       {"/v1/chat/completions", `{` + large + `}`, more},
		"an object in the request": {"/v1/chat/completions", `{"metadata":{` + large + `}}`, more},
		"an entry of a list":       {"/v1/messages", `{"messages":[{"role":"user",` + large + `}]}`, more + 1},
		"deep in an entry":         {"/v1/chat/completions", `{"tools":[{"function":{"parameters":{` + large + `}}}]}`, more},
		"a request of a batch":     {batchRoute, `{"requests":[{"metadata":{` + large + `}}]}`, more},
		"two large objects":        {GenAIRoot, `{"labels":{` + large + `},"generationConfig":{` + large + `}}`, 2 * more},
		"after an object in it":    {"/v1/chat/completions", `{"metadata":{"a":{"b":1},` + large + `}}`, more + 1},
		"an object that is full":   {"/v1/chat/completions", `{"metadata":{` + full + `}}`, 0},
		"many that are full":       {"/v1/chat/completions", `{"a":{` + full + `},"b":{` + full + `},"c":[{` + full + `}]}`, 0},
		"the entries of a list":    {"/v1/chat/completions", `{"a":[` + strings.Repeat(`{"b":1},`, 2*manyKeys) + `1]}`, 0},
		"many objects together":    {"/v1/chat/completions", `{"a":[` + strings.Repeat(`{`+full+`},`, manyKeysTogether/(manyKeys-fewKeys)+1) + `1]}`, (manyKeysTogether/(manyKeys-fewKeys)+1)*(manyKeys-fewKeys) - manyKeysTogether},
		"many small objects":       {"/v1/chat/completions", `{"a":[` + strings.Repeat(`{`+manyFields(fewKeys, `1`)+`},`, manyKeysTogether/fewKeys*2) + `1]}`, 0},
	} {
		t.Run(name, func(t *testing.T) {
			count := countEntries(entryLists[c.route], []byte(c.body))
			if count.keysOfLarge != c.want {
				t.Errorf("%d keys cost more, want %d", count.keysOfLarge, c.want)
			}
			with, _, _, _ := count.memory(NoChecks)
			count.keysOfLarge = 0
			if without, _, _, _ := count.memory(NoChecks); with-without != c.want*largeObjectKeyMemory {
				t.Errorf("they cost %d bytes more, want %d for each", with-without, largeObjectKeyMemory)
			}
		})
	}
}

// normalLargeBodies are the largest shapes that normal requests have.
func normalLargeBodies(t *testing.T) map[string]struct{ route, body string } {
	t.Helper()
	text := func(v any) string {
		b, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		return string(b)
	}
	var schema func(depth, width int) map[string]any
	schema = func(depth, width int) map[string]any {
		if depth == 0 {
			return map[string]any{"type": "string", "description": strings.Repeat("what this field is for ", 4)}
		}
		fields := map[string]any{}
		for i := range width {
			fields[fmt.Sprintf("field_%d", i)] = schema(depth-1, width)
		}
		return map[string]any{"type": "object", "properties": fields, "additionalProperties": false}
	}
	numbers := func(n int) map[string]any {
		m := map[string]any{}
		for i := range n {
			m[fmt.Sprint(i)] = i % 100
		}
		return m
	}
	hello := []any{map[string]any{"role": "user", "content": "hello"}}
	chat := func(field string, value any) string {
		return text(map[string]any{"model": "m", "messages": hello, field: value})
	}
	var tools, wide, items []any
	for i := range 128 {
		tools = append(tools, map[string]any{"type": "function", "function": map[string]any{"name": fmt.Sprintf("tool_%d", i), "parameters": schema(2, 12)}})
	}
	for i := range 128 {
		wide = append(wide, map[string]any{"type": "function", "function": map[string]any{"name": fmt.Sprintf("tool_%d", i), "parameters": schema(1, 100)}})
	}
	for i := range 1000 {
		items = append(items, map[string]any{"model": "m", "messages": []any{map[string]any{"role": "user", "content": strings.Repeat("a question ", 20)}},
			"metadata": map[string]any{"id": i, "customer": "c"}, "max_tokens": 100, "temperature": 0.5})
	}
	short := `{"type":"function","function":{"name":"find_order","parameters":{"type":"object","properties":{` + manyFields(8, `{"type":"string"}`) + `}}}},`
	call := `{"role":"assistant","content":null,"tool_calls":[{"id":"call_1","type":"function","function":{"name":"find_order","arguments":"{\\"id\\":1}"}}]},{"role":"tool","tool_call_id":"call_1","content":"it is on its way"},`
	image := strings.Repeat("iVBORw0KGgoAAAANSUhEUgAA", 1<<20/12) // 2 MiB
	return map[string]struct{ route, body string }{
		"128 tools with large schemas":      {"/v1/chat/completions", chat("tools", tools)},
		"128 tools with short fields":       {"/v1/chat/completions", `{"messages":[],"tools":[` + strings.TrimSuffix(strings.Repeat(short, 128), ",") + `]}`},
		"a chat with 1000 short tool calls": {"/v1/chat/completions", `{"messages":[` + strings.TrimSuffix(strings.Repeat(call, 1000), ",") + `]}`},
		"a deep response schema":            {"/v1/chat/completions", chat("response_format", map[string]any{"type": "json_schema", "json_schema": map[string]any{"name": "n", "schema": schema(5, 5)}})},
		"a chat with 10000 short messages":  {"/v1/chat/completions", `{"messages":[` + strings.TrimSuffix(strings.Repeat(`{"role":"user","content":"`+strings.Repeat("word ", 40)+`"},`, 10000), ",") + `]}`},
		"128 tools with 100 fields each":    {"/v1/chat/completions", chat("tools", wide)},
		"an object schema with 1000 fields": {"/v1/chat/completions", chat("response_format", schema(1, manyKeys))},
		"metadata with 500 keys":            {"/v1/chat/completions", chat("metadata", numbers(500))},
		"logit_bias with 1000 keys":         {"/v1/chat/completions", chat("logit_bias", numbers(manyKeys))},
		"a batch of 1000 requests":          {batchRoute, text(map[string]any{"requests": items})},
		"a tool call with a large input":    {"/v1/messages", text(map[string]any{"model": "m", "messages": []any{map[string]any{"role": "assistant", "content": []any{map[string]any{"type": "tool_use", "id": "a", "name": "f", "input": numbers(manyKeys)}}}}})},
		"a call of Google with large args":  {GenAIRoot, text(map[string]any{"contents": []any{map[string]any{"role": "model", "parts": []any{map[string]any{"functionCall": map[string]any{"name": "f", "args": numbers(manyKeys)}}}}}})},
		"a chat with an image":              {"/v1/chat/completions", chat("messages", []any{map[string]any{"role": "user", "content": []any{map[string]any{"type": "image_url", "image_url": map[string]any{"url": "data:image/png;base64," + image}}}}})},
	}
}

// The room of a normal request is what it was before the keys of large objects cost
// more.
func TestNormalRequestsHaveNoLargeObject(t *testing.T) {
	for name, c := range normalLargeBodies(t) {
		count := countEntries(entryLists[c.route], []byte(c.body))
		if count.keysOfLarge != 0 {
			t.Errorf("%s: %d keys cost more, want none", name, count.keysOfLarge)
		}
		if count.keysAfterFew > manyKeysTogether/10 {
			t.Errorf("%s: %d keys after the first of each object, too near to %d", name, count.keysAfterFew, manyKeysTogether)
		}
		memory, _, _, _ := count.memory(RewritingChecks)
		t.Logf("%s: %d bytes, %d keys, room for %d bytes", name, len(c.body), count.keys, max(memory, plannedPerByte*int64(len(c.body))))
	}
}

func TestAnObjectWithTooManyKeysIsRefused(t *testing.T) {
	large := `"metadata":{` + manyFields(manyKeys+1, `1`) + `}`
	for name, c := range map[string]struct{ body, message string }{
		"a large object": {`{"metadata":{` + manyFields(100_000, `1`) + `}}`, "The request body has too many keys in its objects"},
		"a large object that costs little beside a list":       {`{"a":[` + strings.Repeat("1,", 700_000) + `1],` + large + `}`, "The request body has too many list entries"},
		"a large object that costs little beside the messages": {`{"messages":[` + strings.Repeat("{},", 100_000) + `{}],` + large + `}`, `The request body has too many list entries: 100001 in "messages"`},
		"many small objects by their keys":                     {`{"metadata":{` + manyFields(100_000, `{"b":1}`) + `}}`, "The request body has too many keys in its objects"},
		"many small objects in a list":                         {`{"a":[` + strings.Repeat(`{"b":1},`, 200_000) + `1]}`, "The request body has too many list entries"},
		"many objects":                                         {`{"a":[` + strings.Repeat(`{`+manyFields(manyKeys, `1`)+`},`, 300) + `1]}`, "The request body has too many keys in its objects"},
	} {
		t.Run(name, func(t *testing.T) {
			handler := MaxInFlightBodyBytes(4<<20, 0, 0, 0, 0)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if RoomForEntries(w, r, "/v1/chat/completions", func() CallerChecks { return NoChecks }, []byte(c.body)) {
					t.Error("the body got room")
				}
			}))
			w := httptest.NewRecorder()
			handler.ServeHTTP(w, entriesRequest("{}"))
			var refusal models.ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &refusal); err != nil {
				t.Fatal(err)
			}
			if w.Code != http.StatusRequestEntityTooLarge || refusal.Error.Code != "too_many_entries" || refusal.Error.Message != c.message {
				t.Errorf("status %d: %s, want a 413 that says %q", w.Code, w.Body, c.message)
			}
		})
	}
}

func BenchmarkCountEntries(b *testing.B) {
	message := `{"role":"user","content":"` + strings.Repeat("some words and more ", 25) + `"}`
	texts := func(size int) string {
		return `{"messages":[` + strings.Repeat(message+",", size/len(message)) + message + `]}`
	}
	tool := `{"type":"function","function":{"name":"f","parameters":{"type":"object","properties":{` + manyFields(60, `{"type":"string","description":"a field"}`) + `}}}}`
	for name, text := range map[string]string{
		"texts of 2 MB": texts(2e6), "texts of 20 MB": texts(20e6),
		"image of 2 MB":        `{"messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"` + strings.Repeat("iVBORw0KGgoAAAANSUhEUgAA", 2_000_000/24) + `"}}]}]}`,
		"tools of 2 MB":        `{"messages":[],"tools":[` + strings.Repeat(tool+",", 2_000_000/len(tool)) + tool + `]}`,
		"large object of 2 MB": `{"metadata":{` + manyFields(130_000, `1`) + `}}`,
	} {
		b.Run(name, func(b *testing.B) {
			body := []byte(text)
			b.SetBytes(int64(len(body)))
			for b.Loop() {
				countEntries(chatLists, body)
			}
		})
	}
}
