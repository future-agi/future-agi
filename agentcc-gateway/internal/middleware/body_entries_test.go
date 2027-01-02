package middleware

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/translation/gemini"
)

// brokenBodies have a colon, a bracket or a quote where JSON has none.
var brokenBodies = []string{
	`:`, `"a":1`, `{}:1`, `[]:`, `[1]:2`, `}:`, `{"a":1}}:`, `"messages":[{"a":1}]`, `[:]`, `{:}`, `{"messages":[{}]]:"`,
}

func TestCountEntries(t *testing.T) {
	for _, body := range brokenBodies {
		for _, lists := range entryLists {
			if c := countEntries(lists, []byte(body)); c.keys < 1 {
				t.Errorf("%s: %d keys, want what it has", body, c.keys)
			}
		}
	}
	type entries struct{ objects, strs, numbers int64 }
	for name, c := range map[string]struct {
		route, body, list string
		want              entries
		keys, maps        int64
	}{
		"objects and nulls":         {"/v1/chat/completions", `{"messages":[{}, {} ,null]}`, "messages", entries{objects: 3}, 1, 1},
		"a list in an entry":        {"/v1/chat/completions", `{"messages":[{"content":["a","b",{}]},{}]}`, "content", entries{objects: 1, strs: 2}, 2, 1},
		"back in the outer list":    {"/v1/chat/completions", `{"messages":[{"content":["a"]},{},{}]}`, "messages", entries{objects: 3}, 2, 1},
		"key in capitals":           {"/v1/chat/completions", `{"MESSAGES":[{},{}]}`, "messages", entries{objects: 2}, 1, 1},
		"escaped key":               {"/v1/chat/completions", `{"mess\u0061ges":[{},{}]}`, "messages", entries{objects: 2}, 1, 1},
		"brackets in a text":        {"/v1/chat/completions", `{"messages":[{"content":"[{},{}] \"[{}\" \\"},{}]}`, "messages", entries{objects: 2}, 2, 1},
		"spaces and lines":          {"/v1/chat/completions", "{ \"messages\" : [\n {} ,\t{}\r\n] }", "messages", entries{objects: 2}, 1, 1},
		"a list in a list":          {"/v1/embeddings", `{"input":[[1,2],[-3.5e1]]}`, "input", entries{objects: 2}, 1, 1},
		"texts":                     {"/v1/embeddings", `{"input":["","a"]}`, "input", entries{strs: 2}, 1, 1},
		"another route's list":      {"/v1/embeddings", `{"messages":[{},{}]}`, "", entries{objects: 2}, 1, 1},
		"messages of a batch":       {"/v1/batches", `{"requests":[{"messages":[{},{}]},{"messages":[{}]}]}`, "messages", entries{objects: 3}, 3, 1},
		"parts of Google's API":     {GenAIRoot, `{"contents":[{"parts":[{},{}]}]}`, "parts", entries{objects: 2}, 2, 1},
		"numbers in no known list":  {"/v1/chat/completions", `{"a":[1,2,[3]]}`, "", entries{objects: 1, numbers: 3}, 1, 1},
		"objects outside the lists": {"/v1/chat/completions", `{"messages":[{}],"a":[{"b":1},{}],"c":{"d":{"e":1,"f":2}}}`, "", entries{objects: 2}, 7, 4},
		"what an entry has in it":   {"/v1/chat/completions", `{"messages":[{"a":[{"b":1},2],"content":[{"c":{"d":1}}]}]}`, "content", entries{objects: 1}, 6, 3},
		"after an entry":            {"/v1/chat/completions", `{"messages":[{"content":[{}]}],"a":{"b":1}}`, "messages", entries{objects: 1}, 4, 2},
		"a request of a batch":      {"/v1/batches", `{"requests":[{"a":{"b":1},"messages":[{"c":{"d":1}}]}]}`, "requests", entries{objects: 1}, 6, 3},
		"arguments in a part":       {GenAIRoot, `{"contents":[{"parts":[{"functionCall":{"args":{"a":1}}}]}]}`, "parts", entries{objects: 1}, 5, 3},
		"no end":                    {"/v1/chat/completions", `{"messages":[{},{"content":"a`, "messages", entries{objects: 2}, 2, 1},
		"an escape at the end":      {"/v1/chat/completions", `{"messages":[{},"\`, "messages", entries{objects: 1, strs: 1}, 1, 1},
		"ends without a start":      {"/v1/chat/completions", `]]}}{"messages":[{}]}`, "messages", entries{objects: 1}, 1, 1},
		"empty":                     {"/v1/chat/completions", ``, "messages", entries{}, 0, 0},
	} {
		t.Run(name, func(t *testing.T) {
			lists := entryLists[c.route]
			count, at := countEntries(lists, []byte(c.body)), len(lists)
			for i, l := range lists {
				if l.name == c.list {
					at = i
				}
			}
			if got := (entries{count.objects[at], count.strs[at], count.number[at]}); got != c.want || count.keys != c.keys || count.maps != c.maps {
				t.Errorf("%+v, %d keys and %d objects with keys, want %+v, %d and %d", got, count.keys, count.maps, c.want, c.keys, c.maps)
			}
		})
	}
	if deep := countEntries(nil, []byte(strings.Repeat("[", 1<<20))); deep.objects[0] > 20000 {
		t.Errorf("read %d levels, a decoder stops at 10,000", deep.objects[0])
	}
}

// knownEntries counts the entries of lists in valid JSON with the tokens of a decoder:
// the objects, lists and nulls, the strings, and the numbers and booleans.
func knownEntries(t *testing.T, lists []entryList, body []byte) [][3]int64 {
	type level struct {
		list int // -1 for an object, len(lists) for a list without a name
		key  string
		next bool // the next token of an object is a value
	}
	counts, open := make([][3]int64, len(lists)+1), []level{{list: -1, next: true}}
	d := json.NewDecoder(bytes.NewReader(body))
	d.UseNumber()
	for {
		token, err := d.Token()
		if err == io.EOF {
			return counts
		}
		if err != nil {
			t.Fatalf("valid JSON has no tokens: %v", err)
		}
		in, kind := &open[len(open)-1], 2
		switch v := token.(type) {
		case json.Delim:
			if v == '}' || v == ']' {
				open = open[:len(open)-1]
				continue
			}
			kind = 0
		case string:
			if in.list < 0 && !in.next {
				in.key, in.next = v, true
				continue
			}
			kind = 1
		case nil:
			kind = 0
		}
		inner := level{list: -1}
		if token == json.Delim('[') {
			inner.list = len(lists)
			for i, l := range lists {
				if in.list < 0 && strings.EqualFold(l.name, in.key) {
					inner.list = i
					break
				}
			}
		}
		if in.list >= 0 {
			counts[in.list][kind]++
		}
		in.next = false
		if _, opens := token.(json.Delim); opens {
			open = append(open, inner)
		}
	}
}

// The counter reads a body before anything has checked it.
func FuzzCountEntries(f *testing.F) {
	for _, body := range brokenBodies {
		f.Add([]byte(body))
	}
	for _, body := range []string{
		`{"mess\u0061ges":[{},null],"\u004dESSAGE\u017f":["a",1],"\\":[1],"\"messages\"":[{}],"\ud800":[2]}`,
		`{"contents":[{"parts":[{"functionCall":{"args":{"a":[1,true]}}},"b"]}],"input":[[1,-2.5e3],[],"c"]}`,
		`{"input":` + strings.Repeat("[", 9990) + strings.Repeat("]", 9990) + `}`,
		strings.Repeat(`{"messages":[`, 6000),
		`[]`, `null`, `"messages"`, ` 1 `,
	} {
		f.Add([]byte(body))
	}
	whole := `{"requests":[{"messages":[{"content":["\"]",{"type":"text"}],"tool_calls":[null,{}]}, 7 ],"stop":["a"]}],"tools":[]}`
	for end := range len(whole) + 1 {
		f.Add([]byte(whole[:end]))
	}
	f.Fuzz(func(t *testing.T, body []byte) {
		valid := json.Valid(body)
		for route, lists := range entryLists {
			c := countEntries(lists, body)
			for checks := NoChecks; checks <= RewritingChecks; checks++ {
				if total, _, entries, each := c.memory(checks); total < 0 || entries < 0 || each < 0 {
					t.Errorf("%s: %d bytes for %d entries of %d", route, total, entries, each)
				}
			}
			if c.maps < 0 || c.keysOfLarge < 0 || c.keysAfterFew < c.keysOfLarge || c.keys < c.keysAfterFew {
				t.Errorf("%s: %d keys, %d after the first of each object, %d that cost more, %d objects with keys", route, c.keys, c.keysAfterFew, c.keysOfLarge, c.maps)
			}
			var want [][3]int64
			if valid {
				want = knownEntries(t, lists, body)
			}
			for i := range len(lists) + 1 {
				got := [3]int64{c.objects[i], c.strs[i], c.number[i]}
				if min(got[0], got[1], got[2]) < 0 {
					t.Errorf("%s: list %d has %v entries", route, i, got)
				}
				if valid && i < len(lists) && got != want[i] {
					t.Errorf("%s: %s has %v entries, a decoder reads %v", route, lists[i].name, got, want[i])
				}
			}
		}
	})
}

// A long list of short entries is a multiple of its text once it is decoded. What it
// counts for has to be more than what the decoded request, or the chat request that
// the checks read, keeps.
func TestEntriesCountForWhatTheyKeep(t *testing.T) {
	into := func(v any) func([]byte) (any, error) {
		return func(body []byte) (any, error) { return v, json.Unmarshal(body, v) }
	}
	chat := func() func([]byte) (any, error) { return into(new(models.ChatCompletionRequest)) }
	messages := func(body []byte) (any, error) {
		view, _, err := anthropic.New().RequestToCanonical(body)
		return view, err
	}
	google := func(body []byte) (any, error) { return gemini.NativeInspectionRequest(body) }
	// These routes keep the list as text at first. The checks read a chat request.
	asChat := func(view interface {
		ChatRequest(context.Context) (*models.ChatCompletionRequest, string)
	}) (any, error) {
		chat, unread := view.ChatRequest(t.Context())
		if unread != "" {
			return nil, errors.New(unread)
		}
		return []any{view, chat}, nil
	}
	responses := func(body []byte) (any, error) { return asChat(requestview.Responses(body)) }
	embeddings := func(body []byte) (any, error) {
		var req models.EmbeddingRequest
		if err := json.Unmarshal(body, &req); err != nil {
			return nil, err
		}
		return asChat(requestview.Embedding(&req))
	}
	stop := func(body []byte) (any, error) {
		var req struct{ Stop []string }
		return &req, json.Unmarshal(body, &req)
	}
	for name, c := range map[string]struct {
		route, before, entry, after string
		decode                      func([]byte) (any, error)
	}{
		"messages":           {"/v1/chat/completions", `{"messages":[`, `{}`, `]}`, chat()},
		"messages with text": {"/v1/chat/completions", `{"messages":[`, `{"content":"a"}`, `]}`, chat()},
		"tools":              {"/v1/chat/completions", `{"tools":[`, `{}`, `]}`, chat()},
		"tool calls":         {"/v1/chat/completions", `{"messages":[{"tool_calls":[`, `{}`, `]}]}`, chat()},
		"stop":               {"/v1/chat/completions", `{"stop":[`, `"a"`, `]}`, stop},
		"batch": {"/v1/batches", `{"requests":[`, `{}`, `]}`, into(new(struct {
			Requests []*models.ChatCompletionRequest
		}))},
		"embeddings texts": {"/v1/embeddings", `{"input":[`, `"a"`, `]}`, embeddings},
		"input":            {"/v1/responses", `{"model":"m","input":[`, `{"role":"user","content":"a"}`, `]}`, responses},
		"input parts":      {"/v1/responses", `{"model":"m","input":[{"role":"user","content":[`, `{"type":"input_text","text":"a"}`, `]}]}`, responses},
		"native messages":  {"/v1/messages", `{"model":"m","max_tokens":1,"messages":[`, `{"role":"user","content":"a"}`, `]}`, messages},
		"native content":   {"/v1/messages", `{"model":"m","max_tokens":1,"messages":[{"role":"user","content":[`, `{"type":"text","text":"a"}`, `]}]}`, messages},
		"token count":      {"/v1/count_tokens", `{"model":"m","messages":[`, `{}`, `]}`, into(new(models.CountTokensRequest))},
		"native token count": {"/v1/messages/count_tokens", `{"model":"m","messages":[`, `{"role":"user","content":"a"}`, `]}`, func(body []byte) (any, error) {
			return asChat(requestview.AnthropicCountTokens(body))
		}},
		"documents": {"/v1/rerank", `{"query":"q","documents":[`, `"a"`, `]}`, func(body []byte) (any, error) {
			var req models.RerankRequest
			if err := json.Unmarshal(body, &req); err != nil {
				return nil, err
			}
			return asChat(requestview.Rerank(&req))
		}},
		"parts to count": {GenAIRoot, `{"contents":[{"parts":[`, `{"text":"a"}`, `]}]}`, func(body []byte) (any, error) {
			return asChat(requestview.GeminiCountTokens(body, "m"))
		}},
		"another field": {"/v1/chat/completions", `{"messages":[],"a":[`, `{"b":1}`, `]}`, into(new(map[string]any))},
		"parts":         {GenAIRoot, `{"contents":[{"role":"user","parts":[`, `{"text":"a"}`, `]}]}`, google},
	} {
		t.Run(name, func(t *testing.T) {
			const entries = 20_000
			body := []byte(c.before + strings.Repeat(c.entry+",", entries-1) + c.entry + c.after)
			before := liveHeap()
			decoded, err := c.decode(body)
			if err != nil {
				t.Fatal(err)
			}
			kept := (liveHeap() - before) / entries
			runtime.KeepAlive(decoded)
			memory, _, _, _ := countEntries(entryLists[c.route], body).memory(NoChecks)
			counted := (memory + plannedPerByte*int64(len(body))) / entries
			t.Logf("one entry keeps %d bytes and counts for %d", kept, counted)
			if kept > counted {
				t.Errorf("one entry keeps %d bytes and counts only for %d", kept, counted)
			}
			runtime.KeepAlive(body)
		})
	}
}

// What an entry needs while a check reads or rewrites it was measured on the whole
// gateway, on top of plannedPerByte for its text.
func TestAnEntryCountsForWhatItsCheckNeeds(t *testing.T) {
	for _, c := range []struct {
		route, before, part, after string
		checks                     CallerChecks
		need                       int64
	}{
		{"/v1/chat/completions", `{"messages":[{"content":[`, `{"type":"text","text":"a@b.co"}`, `]}]}`, RewritingChecks, 422},
		{"/v1/responses", `{"input":[{"content":[`, `{"type":"input_text","text":"a"}`, `]}]}`, ReadingChecks, 381},
		{"/v1/responses", `{"input":[{"content":[`, `{"type":"input_text","text":"a@b.co"}`, `]}]}`, RewritingChecks, 942},
		{"/v1/count_tokens", `{"messages":[`, `{}`, `]}`, NoChecks, 532},
		{"/v1/count_tokens", `{"messages":[{"tool_calls":[`, `{}`, `]}]}`, NoChecks, 126},
		{"/v1/messages/count_tokens", `{"messages":[`, `{"role":"user","content":"a@b.co"}`, `]}`, NoChecks, 707},
		{"/v1/messages/count_tokens", `{"messages":[`, `{"role":"user","content":"a@b.co"}`, `]}`, RewritingChecks, 1345},
		{"/v1/messages/count_tokens", `{"messages":[{"role":"user","content":[`, `{"type":"text","text":"a@b.co"}`, `]}]}`, RewritingChecks, 713},
		{"/v1/messages/count_tokens", `{"system":[`, `{"type":"text","text":"a@b.co"}`, `]}`, RewritingChecks, 598},
		{"/v1/messages/count_tokens", `{"tools":[`, `{"name":"a"}`, `]}`, ReadingChecks, 480},
		{"/v1/rerank", `{"documents":[`, `"a"`, `]}`, ReadingChecks, 409},
		{"/v1/rerank", `{"documents":[`, `"a@b.co"`, `]}`, RewritingChecks, 1167},
		{"/v1/search", `{"query":[`, `"a"`, `]}`, ReadingChecks, 409},
		{"/v1/search", `{"query":[`, `"a@b.co"`, `]}`, RewritingChecks, 1167},
		{assistantsAPI, `{"query":[`, `"a@b.co"`, `]}`, ReadingChecks, 703},
		{assistantsAPI, `{"query":[`, `"a@b.co"`, `]}`, RewritingChecks, 1302},
		{assistantsAPI, `{"messages":[`, `{"role":"user","content":"a@b.co"}`, `]}`, ReadingChecks, 705},
		{assistantsAPI, `{"additional_messages":[`, `{"role":"user","content":"a@b.co"}`, `]}`, RewritingChecks, 1387},
		{assistantsAPI, `{"messages":[{"role":"user","content":[`, `{"type":"text","text":"a@b.co"}`, `]}]}`, RewritingChecks, 720},
		{assistantsAPI, `{"tool_outputs":[`, `{"tool_call_id":"a","output":"a@b.co"}`, `]}`, ReadingChecks, 633},
		{assistantsAPI, `{"tool_outputs":[`, `{"tool_call_id":"a","output":"a@b.co"}`, `]}`, RewritingChecks, 1299},
		{assistantsAPI, `{"tools":[`, `{"type":"function","function":{"name":"a"}}`, `]}`, RewritingChecks, 398},
		// A limit of tokens per minute reads these without a check.
		{"/v1/messages", `{"messages":[`, `{"role":"user","content":"a@b.co"}`, `]}`, NoChecks, 936},
		{"/v1/responses", `{"input":[`, `{"role":"user","content":"a@b.co"}`, `]}`, NoChecks, 663},
		{"/v1/responses", `{"input":[{"content":[`, `{"type":"input_text","text":"a@b.co"}`, `]}]}`, NoChecks, 350},
		{assistantsAPI, `{"messages":[`, `{"role":"user","content":"a@b.co"}`, `]}`, NoChecks, 674},
		{assistantsAPI, `{"tool_outputs":[`, `{"tool_call_id":"a","output":"a@b.co"}`, `]}`, NoChecks, 633},
		{assistantsAPI, `{"query":[`, `"a"`, `]}`, NoChecks, 693},
		// A part of a type that the gateway does not know can have a list of texts.
		{"/v1/messages", `{"messages":[{"content":[{"type":"x","text":[`, `"a"`, `]}]}]}`, RewritingChecks, 430},
		{"/v1/messages/count_tokens", `{"messages":[{"content":[{"type":"x","text":[`, `"a"`, `]}]}]}`, NoChecks, 388},
		{"/v1/responses", `{"input":[{"content":[{"type":"x","text":[`, `"a"`, `]}]}]}`, ReadingChecks, 451},
		{assistantsAPI, `{"messages":[{"content":[{"type":"x","text":[`, `"a"`, `]}]}]}`, ReadingChecks, 415},
		// Entries with almost no text, measured on the whole gateway.
		{"/v1/chat/completions", `{"messages":[`, `[]`, `]}`, NoChecks, 582},
		{"/v1/chat/completions", `{"messages":[`, `{}`, `]}`, NoChecks, 417},
		{"/v1/chat/completions", `{"messages":[`, `[]`, `]}`, ReadingChecks, 629},
		{"/v1/chat/completions", `{"messages":[{"content":[`, `[]`, `]}]}`, NoChecks, 202},
		{"/v1/chat/completions", `{"messages":[{"content":[`, `{"a":1}`, `]}]}`, NoChecks, 293},
		{"/v1/chat/completions", `{"messages":[{"content":[`, `""`, `]}]}`, ReadingChecks, 195},
		{"/v1/chat/completions", `{"messages":[{"tool_calls":[`, `{}`, `]}]}`, ReadingChecks, 344},
		{"/v1/completions", `{"prompt":[`, `""`, `]}`, NoChecks, 763},
		{"/v1/embeddings", `{"input":[`, `""`, `]}`, ReadingChecks, 1095},
		{"/v1/count_tokens", `{"messages":[`, `null`, `]}`, NoChecks, 836},
		{"/v1/count_tokens", `{"messages":[{"content":[`, `{"a":1}`, `]}]}`, NoChecks, 243},
		{"/v1/count_tokens", `{"messages":[{"content":[`, `""`, `]}]}`, NoChecks, 145},
		{GenAIRoot, `{"contents":[`, `{"a":1}`, `]}`, ReadingChecks, 741},
		{GenAIRoot, `{"contents":[{"parts":[`, `{"a":1}`, `]}]}`, NoChecks, 640},
		{GenAIRoot, `{"tools":[`, `{"a":1}`, `]}`, NoChecks, 1086},
		{GenAIRoot, `{"tools":[{"functionDeclarations":[`, `{"a":1}`, `]}]}`, ReadingChecks, 880},
		// A list that has no weight of its own.
		{GenAIRoot, `{"safetySettings":[`, `1`, `]}`, NoChecks, 82},
		{GenAIRoot, `{"safetySettings":[`, `{}`, `]}`, NoChecks, 101},
		{"/v1/messages", `{"system":[`, `1`, `]}`, NoChecks, 74},
		{"/v1/messages", `{"system":[`, `""`, `]}`, NoChecks, 101},
		{"/v1/messages", `{"mcp_servers":[`, `{}`, `]}`, NoChecks, 97},
		{"/v1/responses", `{"tools":[`, `1`, `]}`, NoChecks, 75},
		{"/v1/responses", `{"tools":[`, `[]`, `]}`, NoChecks, 95},
		// What a schema has in it is decoded for some providers and checks.
		{"/v1/chat/completions", `{"tools":[{"function":{"parameters":{"enum":[`, `1`, `]}}}]}`, NoChecks, 50},
		{"/v1/chat/completions", `{"tools":[{"function":{"parameters":{"a":[`, `{"b":1}`, `]}}}]}`, NoChecks, 340},
		// null is an empty text there.
		{"/v1/rerank", `{"documents":[`, `null`, `]}`, ReadingChecks, 409},
		{"/v1/search", `{"query":[`, `null`, `]}`, ReadingChecks, 409},
		{GenAIRoot, `{"contents":[{"parts":[`, `{"text":"a@b.co"}`, `]}]}`, NoChecks, 444},
		{GenAIRoot, `{"contents":[{"parts":[`, `{"text":"a@b.co"}`, `]}]}`, ReadingChecks, 455},
		{GenAIRoot, `{"contents":[{"parts":[`, `{"text":"a@b.co"}`, `]}]}`, RewritingChecks, 853},
		{GenAIRoot, `{"contents":[`, `{"role":"user","parts":[{"text":"a@b.co"}]}`, `]}`, NoChecks, 1054},
		{GenAIRoot, `{"contents":[`, `{"role":"user","parts":[{"text":"a@b.co"}]}`, `]}`, RewritingChecks, 1940},
		{GenAIRoot, `{"tools":[{"functionDeclarations":[`, `{"name":"a"}`, `]}]}`, ReadingChecks, 653},
		{GenAIRoot, `{"tools":[{"functionDeclarations":[`, `{"name":"a"}`, `]}]}`, RewritingChecks, 815},
		{GenAIRoot, `{"content":{"parts":[`, `{"text":"a@b.co"}`, `]}}`, ReadingChecks, 511},
		{GenAIRoot, `{"content":{"parts":[`, `{"text":"a@b.co"}`, `]}}`, RewritingChecks, 776},
	} {
		const parts = 1000
		body := c.before + strings.Repeat(c.part+",", parts-1) + c.part + c.after
		if memory, _, _, _ := countEntries(entryLists[c.route], []byte(body)).memory(c.checks); memory/parts < c.need {
			t.Errorf("%s with check %d: an entry counts for %d bytes, and needs %d", c.route, c.checks, memory/parts, c.need)
		}
	}
}

// A decoder makes room for every entry of a list, whatever type it has.
func TestAnEntryOfTheWrongTypeCounts(t *testing.T) {
	const entries = 1000
	for route, lists := range entryLists {
		for _, l := range lists {
			for _, checks := range []CallerChecks{NoChecks, ReadingChecks, RewritingChecks} {
				other := 2 * max(l.object[checks], l.str[checks], l.number[checks])
				for entry, own := range map[string]int64{`1`: l.number[checks], `true`: l.number[checks], `""`: l.str[checks]} {
					if own == 0 {
						own = other
					}
					body := `{"` + l.name + `":[` + strings.Repeat(entry+",", entries-1) + entry + `]}`
					if memory, _, _, _ := countEntries(lists, []byte(body)).memory(checks); memory < entries*own {
						t.Errorf("%s, %s in %q with check %d counts for %d bytes, want %d", route, entry, l.name, checks, memory/entries, own)
					}
				}
			}
		}
	}
	var messages []models.Message
	before := liveHeap()
	if err := json.Unmarshal([]byte(`[`+strings.Repeat(`1,`, entries-1)+`1]`), &messages); err == nil {
		t.Fatal("numbers are messages")
	}
	kept := (liveHeap() - before) / entries
	runtime.KeepAlive(messages)
	if counted := 2 * chatLists[0].object[NoChecks]; kept < 200 || kept > counted {
		t.Errorf("a number in a list of messages keeps %d bytes, want what a message keeps, and at most %d", kept, counted)
	}
}

func TestOnlyRoutesWithAKeyHaveEntryLists(t *testing.T) {
	for path, want := range map[string]string{
		"/v1/chat/completions":                     "/v1/chat/completions",
		"/v1/search":                               "/v1/search",
		"/a2a":                                     "/a2a",
		"/v1/a2a":                                  "/a2a",
		"/v1beta/models/m:generateContent":         GenAIRoot,
		"/v1beta/models/p/m:streamGenerateContent": GenAIRoot,
		"/v1beta/models/m:CountTokens":             GenAIRoot,
		"/v1beta/models/m:embedContent":            GenAIRoot,
		"/v1beta/models/m":                         "",
		"/v1beta":                                  "",
		"/v1beta:countTokens":                      "",
		"/v1/models":                               "",
		"/v1/threads":                              assistantsAPI,
		"/v1/threads/t/runs":                       assistantsAPI,
		"/v1/vector_stores/v/search":               assistantsAPI,
		"/v1/assistants":                           assistantsAPI,
		"/v1/threadsy":                             "",
	} {
		if got := EntryLists(path); got != want {
			t.Errorf("EntryLists(%q) = %q, want %q", path, got, want)
		}
	}
}

func liveHeap() int64 {
	runtime.GC()
	runtime.GC()
	var m runtime.MemStats
	runtime.ReadMemStats(&m)
	return int64(m.HeapAlloc)
}

// entriesBody is a chat request with that many empty messages. In a budget of
// entriesLimit, 28,000 of them need 78 % of it and 60,000 more than one request gets.
func entriesBody(n int) string {
	return `{"messages":[` + strings.Repeat(`{},`, n-1) + `{}]}`
}

const entriesLimit = 4 << 20

// entriesCall is a call that asks for the room of its entries. in is closed when it
// asks, and it ends when end is closed.
type entriesCall struct {
	in, end chan struct{}
	answer  chan *httptest.ResponseRecorder
}

func entriesHandler(t *testing.T, limit int64) (send func(r *http.Request) *entriesCall, budget func() *bodyBudgetTracker) {
	return roomHandler(t, limit, func(w http.ResponseWriter, r *http.Request, body []byte) bool {
		return RoomForEntries(w, r, "/v1/chat/completions", func() CallerChecks { return NoChecks }, body)
	})
}

func roomHandler(t *testing.T, limit int64, hasRoom func(http.ResponseWriter, *http.Request, []byte) bool) (send func(r *http.Request) *entriesCall, budget func() *bodyBudgetTracker) {
	before := bodyBudgetWait
	bodyBudgetWait = time.Minute
	t.Cleanup(func() { bodyBudgetWait = before })
	var tracker atomic.Pointer[bodyBudgetTracker]
	type callKey struct{}
	handler := MaxInFlightBodyBytes(limit, limit/4, 0, 0, 0)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		call := r.Context().Value(callKey{}).(*entriesCall)
		if room, _ := r.Context().Value(bodyRoomKey{}).(*bodyRoom); room != nil {
			tracker.Store(room.tracker)
		}
		body, err := io.ReadAll(r.Body)
		close(call.in)
		if err != nil || !hasRoom(w, r, body) {
			return
		}
		<-call.end
	}))
	send = func(r *http.Request) *entriesCall {
		call := &entriesCall{in: make(chan struct{}), end: make(chan struct{}), answer: make(chan *httptest.ResponseRecorder, 1)}
		go func() {
			w := httptest.NewRecorder()
			handler.ServeHTTP(w, r.WithContext(context.WithValue(r.Context(), callKey{}, call)))
			call.answer <- w
		}()
		<-call.in
		return call
	}
	return send, tracker.Load
}

func entriesRequest(body string) *http.Request {
	return httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
}

func (c *entriesCall) wants(t *testing.T, status int) string {
	t.Helper()
	select {
	case w := <-c.answer:
		if w.Code != status {
			t.Fatalf("status %d, want %d: %s", w.Code, status, w.Body)
		}
		return w.Body.String()
	case <-time.After(10 * time.Second):
		t.Fatalf("no answer, want %d", status)
		return ""
	}
}

// Many short entries need more room than their bytes, so a second such body waits for
// the end of the first, and all of the room comes back.
func TestEntriesWaitForRoom(t *testing.T) {
	for name, chunked := range map[string]bool{"known length": false, "chunked": true} {
		t.Run(name, func(t *testing.T) {
			send, budget := entriesHandler(t, entriesLimit)
			request := func() *http.Request {
				r := entriesRequest(entriesBody(28_000))
				if chunked {
					r.ContentLength = -1
				}
				return r
			}
			first := send(request())
			for start := time.Now(); heldBy(budget()) < entriesLimit/4; time.Sleep(time.Millisecond) {
				if time.Since(start) > 5*time.Second {
					t.Fatalf("the first body holds %d bytes, want more than a quarter of %d", heldBy(budget()), entriesLimit)
				}
			}
			second := send(request())
			untilWaiting(t, budget(), 1)
			close(second.end)
			close(first.end)
			first.wants(t, http.StatusOK)
			second.wants(t, http.StatusOK)
			if held := heldBy(budget()); held != 0 {
				t.Errorf("%d bytes are still held after the last answer", held)
			}
		})
	}
}

func heldBy(b *bodyBudgetTracker) int64 {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.total
}

// Bodies that wait hold the room of their bytes. When nothing else runs, one of them
// gets the rest: none could start otherwise.
func TestBodiesThatWaitForEntriesDoNotBlockEachOther(t *testing.T) {
	send, budget := entriesHandler(t, entriesLimit)
	running := send(entriesRequest(`{"messages":[{"content":"` + strings.Repeat("a", entriesLimit*8/10) + `"}]}`))
	var calls []*entriesCall
	for i := range 2 {
		calls = append(calls, send(entriesRequest(entriesBody(42_000)))) // 117 % of the limit
		close(calls[i].end)
		untilWaiting(t, budget(), i+1)
	}
	close(running.end)
	for _, call := range append(calls, running) {
		call.wants(t, http.StatusOK)
	}
}

func TestTooManyEntries(t *testing.T) {
	send, _ := entriesHandler(t, entriesLimit)
	for name, entry := range map[string]string{
		"empty": `{}`,
		"short": `{"role":"user","content":"a"}`,
	} {
		t.Run(name, func(t *testing.T) {
			body := func(n int) string {
				return `{"model":"m","messages":[` + strings.Repeat(entry+",", n-1) + entry + `]}`
			}
			got := send(entriesRequest(body(100_000))).wants(t, http.StatusRequestEntityTooLarge)
			var refusal models.ErrorResponse
			if err := json.Unmarshal([]byte(got), &refusal); err != nil {
				t.Fatal(err)
			}
			var possible int
			if _, err := fmt.Sscanf(refusal.Error.Message, `The request body has too many list entries: 100000 in "messages", and at most %d are possible`, &possible); err != nil || refusal.Error.Code != "too_many_entries" {
				t.Fatalf("the answer names no number: %s", got)
			}
			// The number is one that runs, and not much less than what does.
			call := send(entriesRequest(body(possible)))
			close(call.end)
			call.wants(t, http.StatusOK)
			send(entriesRequest(body(possible+possible/50))).wants(t, http.StatusRequestEntityTooLarge)
		})
	}

	// A batch may hold less than that, so its answer has no number.
	h := MaxInFlightBodyBytes(entriesLimit, 0, 0, 0, 0)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if RoomForEntries(w, r, r.URL.Path, func() CallerChecks { return NoChecks }, body) {
			t.Error("a batch with too many entries got room")
		}
	}))
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/v1/batches", strings.NewReader(`{"requests":[`+entriesBody(100_000)+`]}`)))
	if w.Code != http.StatusRequestEntityTooLarge || !strings.Contains(w.Body.String(), `"too_many_entries"`) || !strings.Contains(w.Body.String(), "several smaller batches") {
		t.Errorf("a batch = %d %s, want a 413 that says to send smaller batches", w.Code, w.Body)
	}
}

// The same body needs more room when the checks of its caller read or rewrite it.
func TestChecksOfTheCallerNeedRoom(t *testing.T) {
	body := entriesBody(43_000)
	for checks, want := range map[CallerChecks]bool{NoChecks: true, RewritingChecks: false} {
		h := MaxInFlightBodyBytes(entriesLimit, 0, 0, 0, 0)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if got := RoomForEntries(w, r, r.URL.Path, func() CallerChecks { return checks }, []byte(body)); got != want {
				t.Errorf("with checks %d the body got room: %v, want %v", checks, got, want)
			}
		}))
		h.ServeHTTP(httptest.NewRecorder(), entriesRequest(body))
	}
}

// A body that was read before the limit gets the answer at once.
func TestEntriesOfAReadBodyDoNotWait(t *testing.T) {
	send, budget := entriesHandler(t, entriesLimit)
	running := send(entriesRequest(entriesBody(28_000)))
	defer close(running.end)
	for end := time.Now().Add(10 * time.Second); heldBy(budget()) < entriesLimit/4; time.Sleep(time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("the first body got no room")
		}
	}
	r := entriesRequest(entriesBody(28_000))
	send(r.WithContext(WithBodyAlreadyRead(r.Context()))).wants(t, http.StatusServiceUnavailable)
}

func TestEntriesWithoutALimit(t *testing.T) {
	handler := MaxInFlightBodyBytes(0, 0, 0, 0, 0)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !RoomForEntries(w, r, "/v1/chat/completions", nil, []byte(entriesBody(1<<20))) {
			t.Error("a gateway without the limit refused the body")
		}
	}))
	handler.ServeHTTP(httptest.NewRecorder(), entriesRequest("{}"))
}

// A body of normal texts needs no more than its bytes, also when a check rewrites it.
func TestNormalTextsNeedNoRoomForEntries(t *testing.T) {
	message := `{"role":"user","content":"` + strings.Repeat("some words and more ", 25) + `"}`
	tokenIDs := `[` + strings.Repeat("1234,", 499) + `5678]`
	for route, body := range map[string]string{
		"/v1/chat/completions": `{"messages":[` + strings.Repeat(message+",", 2000) + message + `]}`,
		"/v1/embeddings":       `{"input":[` + strings.Repeat(tokenIDs+",", 600) + tokenIDs + `]}`,
		"/v1/completions":      `{"prompt":[` + strings.Repeat(tokenIDs+",", 600) + tokenIDs + `]}`,
	} {
		memory, _, _, _ := countEntries(entryLists[route], []byte(body)).memory(RewritingChecks)
		if planned := int64(plannedPerByte * len(body)); memory > planned {
			t.Errorf("%s: the entries count for %d bytes, more than the %d planned for the body", route, memory, planned)
		}
	}
}

// When one body that waits for its entries gets the rest of the budget, it runs: no
// other one starts beside it.
func TestOnlyOneBodyGetsTheRestForItsEntries(t *testing.T) {
	b := &bodyBudgetTracker{totalLimit: 100, byOrg: map[string]int64{}}
	wait := func(name string, own, n int64) *waitingBody {
		b.total += own
		w := &waitingBody{org: bodyTenant{key: name}, own: own, n: n, fits: make(chan struct{})}
		b.waiting = append(b.waiting, w)
		return w
	}
	b.total = 10 // a call that runs
	first, second, third := wait("a", 5, 60), wait("b", 70, 50), wait("c", 5, 100)
	b.release(bodyTenant{key: "running"}, 10)
	started := 0
	for _, w := range []*waitingBody{first, second, third} {
		select {
		case <-w.fits:
			started++
		default:
		}
	}
	if started != 1 || len(b.waiting) != 2 {
		t.Errorf("%d bodies started and %d wait, want 1 and 2", started, len(b.waiting))
	}
}

// The texts in the options of a request get their room beside its body: of two requests
// that hold their bodies and need most of the room, one waits for the end of the other.
func TestOptionTextsWaitForRoom(t *testing.T) {
	texts := budgetTexts(entriesLimit*3/4, ReadingChecks)
	asks := []chan struct{}{make(chan struct{}), make(chan struct{})}
	send, budget := roomHandler(t, entriesLimit, func(w http.ResponseWriter, r *http.Request, body []byte) bool {
		<-asks[body[0]-'0']
		return hasRoomForTexts(w, r, ReadingChecks, OptionTexts{All: texts}, body)
	})
	first := send(entriesRequest(strings.Repeat("0", entriesLimit/4)))
	second := send(entriesRequest(strings.Repeat("1", entriesLimit/4)))
	close(asks[0])
	for end := time.Now().Add(5 * time.Second); heldBy(budget()) < entriesLimit*7/8; time.Sleep(time.Millisecond) {
		if time.Now().After(end) {
			t.Fatalf("%d bytes are held, want the room of the first request's texts too", heldBy(budget()))
		}
	}
	close(asks[1])
	untilWaiting(t, budget(), 1)
	close(second.end)
	close(first.end)
	first.wants(t, http.StatusOK)
	second.wants(t, http.StatusOK)
	if held := heldBy(budget()); held != 0 {
		t.Errorf("%d bytes are still held after the last answer", held)
	}
}

// A request with too many texts for a check hears how many are possible.
func TestTooManyOptionTextsAreRefused(t *testing.T) {
	const most = 2 * (entriesLimit + entriesLimit/4)
	read, rewritten := budgetTexts(most, ReadingChecks), budgetTexts(most, RewritingChecks)
	for name, tc := range map[string]struct {
		checks CallerChecks
		texts  OptionTexts
		status int
	}{
		"as many as are possible":                    {ReadingChecks, OptionTexts{All: read}, http.StatusOK},
		"more":                                       {ReadingChecks, OptionTexts{All: 2 * read}, http.StatusRequestEntityTooLarge},
		"more without a check":                       {NoChecks, OptionTexts{All: 2 * read}, http.StatusOK},
		"more, which are empty":                      {ReadingChecks, OptionTexts{All: 2 * read, Empty: 2 * read}, http.StatusOK},
		"many bytes that are read":                   {ReadingChecks, OptionTexts{All: read, Bytes: entriesLimit / 4}, http.StatusOK},
		"as many as can be rewritten":                {RewritingChecks, OptionTexts{All: rewritten}, http.StatusOK},
		"many bytes to rewrite":                      {RewritingChecks, OptionTexts{All: rewritten, Bytes: entriesLimit / 4}, http.StatusRequestEntityTooLarge},
		"many bytes of a single text":                {RewritingChecks, OptionTexts{All: 1, Bytes: entriesLimit / 4}, http.StatusOK},
		"a single text of more bytes than the limit": {RewritingChecks, OptionTexts{All: 1, Bytes: 2 * most}, http.StatusOK},
	} {
		send, _ := roomHandler(t, entriesLimit, func(w http.ResponseWriter, r *http.Request, body []byte) bool {
			return hasRoomForTexts(w, r, tc.checks, tc.texts, body)
		})
		call := send(entriesRequest(strings.Repeat("a", entriesLimit/4)))
		close(call.end)
		got := call.wants(t, tc.status)
		if tc.status == http.StatusOK {
			continue
		}
		// So many of the same kind are possible.
		var possible int64
		_, after, _ := strings.Cut(got, "at most ")
		if _, err := fmt.Sscanf(after, "%d are possible", &possible); err != nil || !strings.Contains(got, `"too_many_entries"`) {
			t.Fatalf("%s: the answer is %s", name, got)
		}
		number, bytes := tc.texts.memory(tc.checks)
		if memory := float64(number+bytes) * float64(possible) / float64(tc.texts.All); memory > most*plannedPerByte || memory < most*plannedPerByte*0.99 {
			t.Errorf("%s: %d are possible, which take %.0f bytes of %d", name, possible, memory, most*plannedPerByte)
		}
	}
}

// A caller whose policy hides errors gets these two as they are.
func TestRefusalsForRoomAreTheGatewaysOwn(t *testing.T) {
	for _, refusal := range []*models.APIError{errTooManyEntries("too many"), errInFlightBodyExceeded(t.Context())} {
		shown := refusal.InspectedLimitRefusal()
		if shown == nil || shown.Status != refusal.Status || shown.Code != refusal.Code || shown.Message != refusal.Message || shown.RetryAfterSec != refusal.RetryAfterSec {
			t.Errorf("%s is shown as %+v", refusal.Code, shown)
		}
	}
}

// Two requests that both hold their bodies when they ask for the room of their texts do not
// wait for each other.
func TestRequestsThatWaitForOptionTextsDoNotBlockEachOther(t *testing.T) {
	both := make(chan struct{})
	var asked atomic.Int64
	send, _ := roomHandler(t, entriesLimit, func(w http.ResponseWriter, r *http.Request, body []byte) bool {
		if asked.Add(1) == 2 {
			close(both)
		}
		<-both
		return hasRoomForTexts(w, r, RewritingChecks, OptionTexts{All: budgetTexts(2*entriesLimit, RewritingChecks)}, body)
	})
	var calls []*entriesCall
	for range 2 {
		call := send(entriesRequest(strings.Repeat("a", entriesLimit/4)))
		close(call.end)
		calls = append(calls, call)
	}
	for _, call := range calls {
		call.wants(t, http.StatusOK)
	}
}

func hasRoomForTexts(w http.ResponseWriter, r *http.Request, checks CallerChecks, texts OptionTexts, body []byte) bool {
	refusal := RoomForOptionTexts(r.Context(), checks, texts, int64(len(body)))
	if refusal != nil {
		models.WriteError(w, refusal)
	}
	return refusal == nil
}

// budgetTexts is how many texts fit into the memory that room bytes of bodies stand for.
func budgetTexts(room int64, checks CallerChecks) int64 {
	return room * plannedPerByte / optionTexts[checks]
}
