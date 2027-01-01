package middleware

import (
	"bytes"
	"cmp"
	"encoding/json"
	"strings"
)

// CallerChecks says what the checks of a caller do with the text of a request.
type CallerChecks int

const (
	NoChecks CallerChecks = iota
	ReadingChecks
	RewritingChecks
)

// entryList is a list of a request that is decoded into something larger than its
// text. The numbers are the memory of one entry in bytes, for each CallerChecks, on
// top of plannedPerByte for its text: an object, list or null, a string, a number.
type entryList struct {
	name                string
	object, str, number [3]int64
}

const (
	// plannedPerByte is the memory that the byte budget plans for each byte of a body.
	plannedPerByte = 5
	// keyMemory is what an object key costs while its object is decoded.
	keyMemory = 48
	// manyKeys is more keys than an object of a normal request has. Each further key of
	// the same object costs largeObjectKeyMemory on top: it is copied from map to map.
	manyKeys             = 1000
	largeObjectKeyMemory = 250
	// manyKeysTogether is more than all objects of a normal request have after the first
	// fewKeys of each, which the weight of a list entry covers. Each further one costs
	// the same as a key of a large object.
	fewKeys          = 16
	manyKeysTogether = 200_000
	// objectMemory is what an object with a key costs besides its keys, where nothing
	// but its own fields is known of it.
	objectMemory = 240
	// numberMemory is what a number in a list costs there.
	numberMemory = 82
	// leastMemory is what an object or a text in any list costs.
	leastMemory = 101
)

func always(n int64) [3]int64 { return [3]int64{n, n, n} }

var (
	chatContent = entryList{name: "content", object: [3]int64{250, 250, 390}, str: [3]int64{195, 195, 470}}
	stopTexts   = entryList{name: "stop", object: always(340), str: always(340)}
	chatLists   = []entryList{
		{name: "messages", object: [3]int64{585, 630, 630}},
		{name: "tools", object: [3]int64{345, 345, 435}},
		{name: "tool_calls", object: always(345)},
		chatContent,
		stopTexts,
	}

	// embedded are texts that become a chat request each for the checks.
	embedded = [3]int64{525, 1095, 1575}
	// readTexts are the same on a route whose body a limit of tokens per minute reads.
	readTexts = [3]int64{720, 720, 1575}
	// optionTexts are the texts in the options of a picture or speech request, and
	// emptyOptionTexts those of them that are empty. A check that rewrites them copies
	// their bytes too: optionBytes is all that a byte of a text costs then.
	optionTexts      = [3]int64{0, 1100, 1450}
	emptyOptionTexts = [3]int64{0, 300, 300}
	optionBytes      = [3]int64{0, 0, 10}
	// partTexts are the texts in a content part of a type that the gateway does not know.
	partTexts = entryList{name: "text", object: always(470), str: always(470)}

	// entryLists are the lists of each route's body, by the names of their keys. A limit
	// of tokens per minute reads a body as a check does, so what is decoded only to be
	// read costs the same without a check.
	entryLists = map[string][]entryList{
		"/v1/chat/completions": chatLists,
		batchRoute:             append([]entryList{{name: "requests", object: always(batchItemMemory)}}, chatLists...),
		"/v1/messages": {
			{name: "messages", object: always(920)},
			{name: "tools", object: always(460)},
			{name: "content", object: [3]int64{490, 490, 500}, str: [3]int64{490, 490, 500}},
			partTexts,
			{name: "stop_sequences", object: always(340), str: always(340)},
		},
		"/v1/responses": {
			{name: "input", object: [3]int64{880, 880, 1500}},
			{name: "content", object: [3]int64{350, 350, 1020}, str: chatContent.str},
			partTexts,
		},
		"/v1/embeddings": {
			{name: "input", object: always(320), str: embedded, number: always(320)},
		},
		"/v1/completions": {
			{name: "prompt", object: always(510), str: [3]int64{765, 765, 1575}, number: always(320)},
			stopTexts,
		},
		GenAIRoot: {
			{name: "parts", object: [3]int64{595, 595, 810}},
			{name: "contents", object: [3]int64{695, 695, 1000}},
			{name: "tools", object: always(1040)},
			{name: "functionDeclarations", object: [3]int64{835, 835, 900}},
			{name: "function_declarations", object: [3]int64{835, 835, 900}},
			{name: "stopSequences", object: always(340), str: always(340)},
			{name: "stop_sequences", object: always(340), str: always(340)},
		},
		// It counts the tokens itself, and no check reads it.
		"/v1/count_tokens": {
			{name: "messages", object: always(840)},
			{name: "tool_calls", object: always(130)},
			{name: "content", object: always(195), str: always(145)},
		},
		"/v1/messages/count_tokens": {
			{name: "messages", object: [3]int64{690, 690, 1260}},
			{name: "content", object: [3]int64{270, 270, 630}},
			partTexts,
			{name: "system", object: [3]int64{300, 300, 520}},
			{name: "tools", object: [3]int64{460, 460, 480}},
		},
		"/v1/rerank": {
			{name: "documents", object: [3]int64{525, 525, 1180}, str: [3]int64{525, 525, 1180}},
		},
		"/v1/search": {
			{name: "query", object: readTexts, str: readTexts},
		},
		"/a2a": {
			{name: "parts", object: always(595)},
		},
		// They go to the provider as they came, and are decoded only to be read.
		assistantsAPI: {
			{name: "messages", object: [3]int64{650, 650, 1320}},
			{name: "additional_messages", object: [3]int64{650, 650, 1320}},
			{name: "content", object: [3]int64{270, 270, 630}},
			partTexts,
			{name: "tool_outputs", object: [3]int64{560, 560, 1230}},
			{name: "tools", object: [3]int64{90, 90, 260}},
			{name: "query", object: readTexts, str: readTexts},
		},
	}
)

// assistantsAPI stands for the bodies of assistants, threads and vector stores, where a
// field means the same in each body that has it.
const assistantsAPI = "assistants"

// EntryLists names the lists that count in the body of a POST to path, see
// RoomForEntries. It is "" for a route whose body is not counted.
func EntryLists(path string) string {
	if strings.HasPrefix(path, GenAIRoot+"/") {
		action := strings.ToLower(path)
		for _, name := range []string{"generatecontent", "counttokens", "embedcontent"} {
			if strings.HasSuffix(action, name) {
				return GenAIRoot
			}
		}
		return ""
	}
	if path == "/a2a" || path == "/v1/a2a" {
		return "/a2a"
	}
	if _, ok := entryLists[path]; ok && strings.HasPrefix(path, "/v1/") {
		return path
	}
	for _, api := range []string{"/v1/assistants", "/v1/threads", "/v1/vector_stores"} {
		if rest, ok := strings.CutPrefix(path, api); ok && (rest == "" || rest[0] == '/') {
			return assistantsAPI
		}
	}
	return ""
}

// entryCount is how many entries the lists of a body have. The place after the last
// list is for all others.
type entryCount struct {
	lists                 []entryList
	objects, strs, number []int64 // one for each of the lists, and one for all others
	keys, maps            int64
	keysAfterFew          int64 // the keys of all objects, after the first fewKeys of each
	keysOfLarge           int64 // those that cost largeObjectKeyMemory
}

// memory is what the entries cost once they are decoded, and which list costs most, if
// it is one of the lists with a name. each is the share of one entry of that list in all
// of it: the keys and the other lists come along with the entries.
func (c *entryCount) memory(checks CallerChecks) (total int64, most entryList, entries, each int64) {
	highest := c.keysOfLarge * largeObjectKeyMemory
	total = c.keys*keyMemory + highest + c.maps*objectMemory
	for i := range len(c.lists) + 1 {
		l := entryList{number: always(numberMemory)}
		if i < len(c.lists) {
			l = c.lists[i]
		}
		object, str, number := max(l.object[checks], leastMemory), l.str[checks], l.number[checks]
		if i < len(c.lists) {
			// A decoder makes room for an entry of the wrong type too before it refuses
			// it, and it grows such a list as it goes.
			other := 2 * max(object, str, number)
			str, number = cmp.Or(str, other), cmp.Or(number, other)
		}
		cost := c.objects[i]*object + c.strs[i]*max(str, leastMemory) + c.number[i]*number
		total += cost
		if cost > highest {
			highest, most, entries = cost, l, c.objects[i]+c.strs[i]+c.number[i]
		}
	}
	if most.name == "" || c.maps*objectMemory > highest {
		return total, entryList{}, 0, 0
	}
	return total, most, entries, (total + entries - 1) / entries
}

// ofKeys is what the keys cost, with the objects that are the value of a key. It can be
// too low, also below 0, when a list has empty objects. Only the message goes by it.
func (c *entryCount) ofKeys() int64 {
	inLists := c.objects[len(c.lists)] // each of these may be one of maps
	return c.keys*keyMemory + c.keysOfLarge*largeObjectKeyMemory + (c.maps-inLists)*objectMemory
}

// These stand for an open object where an open list has its number.
const (
	inObject = -1 // an object that may still get its first key
	inEntry  = -2 // one that is counted
)

// countEntries counts the entries of the lists of a JSON body in one pass, without
// decoding it. What is no valid JSON gets some count: its handler refuses it.
func countEntries(lists []entryList, body []byte) *entryCount {
	n := len(lists) + 1
	each := make([]int64, 3*n)
	c := &entryCount{lists: lists, objects: each[:n], strs: each[n : 2*n], number: each[2*n:]}
	type level struct {
		in       int // the list that it is, or one of the marks above
		keys     int
		tokenIDs bool // its numbers stay text
	}
	var open []level
	var text []byte // the last string
	afterKey := false
	for i := 0; i < len(body); i++ {
		in := inEntry // outside everything, there is nothing to count
		if len(open) > 0 {
			in = open[len(open)-1].in
		}
		switch b := body[i]; b {
		case ' ', '\t', '\r', '\n', ',':
		case '"':
			start := i + 1
			i = stringEnd(body, start)
			text, afterKey = body[start:i], false
			if in >= 0 {
				c.strs[in]++
			}
		case ':':
			c.keys++
			afterKey = true
			if len(open) > 0 {
				object := &open[len(open)-1]
				if object.keys++; object.keys > fewKeys {
					c.keysAfterFew++
					if object.keys > manyKeys || c.keysAfterFew > manyKeysTogether {
						c.keysOfLarge++
					}
				}
			}
			if in == inObject {
				c.maps++
				open[len(open)-1].in = inEntry
			}
		case '{', '[':
			if in >= 0 {
				c.objects[in]++
			}
			if len(open) > 10000 {
				return c // deeper than a decoder reads
			}
			next := inObject
			switch {
			case b == '[' && afterKey:
				next = listNamed(lists, text)
			case b == '[':
				next = len(lists)
			case in >= 0 && in < len(lists):
				next = inEntry
			}
			tokenIDs := in >= 0 && in < len(lists) && lists[in].number[0] > 0
			open, afterKey = append(open, level{in: next, tokenIDs: tokenIDs}), false
		case '}', ']':
			open, afterKey = open[:max(len(open)-1, 0)], false
		default:
			if in >= 0 {
				if b == 'n' {
					c.objects[in]++ // null is a whole entry
				} else if !open[len(open)-1].tokenIDs {
					c.number[in]++
				}
			}
			for i+1 < len(body) && body[i+1] != ',' && body[i+1] != ']' && body[i+1] != '}' {
				i++
			}
			afterKey = false
		}
	}
	return c
}

// listNamed is the place of the list whose key has the JSON text raw. A decoder
// ignores the case of a key.
func listNamed(lists []entryList, raw []byte) int {
	key := string(raw)
	if bytes.IndexByte(raw, '\\') >= 0 {
		_ = json.Unmarshal([]byte(`"`+key+`"`), &key)
	}
	for i, l := range lists {
		if strings.EqualFold(l.name, key) {
			return i
		}
	}
	return len(lists)
}

// stringEnd is where the JSON string that starts at i ends: at its closing quote, or
// at the end of body.
func stringEnd(body []byte, i int) int {
	quote := -1
	for {
		if quote < i {
			next := bytes.IndexByte(body[min(i, len(body)):], '"')
			if next < 0 {
				return len(body)
			}
			quote = i + next
		}
		escape := bytes.IndexByte(body[i:quote], '\\')
		if escape < 0 {
			return quote
		}
		i += escape + 2
	}
}
