package middleware

import (
	"bytes"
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
	// leastMemory is what an entry of any list costs.
	leastMemory = 60
)

func always(n int64) [3]int64 { return [3]int64{n, n, n} }

var (
	chatContent = entryList{name: "content", object: [3]int64{120, 120, 190}, str: [3]int64{110, 120, 260}}
	stopTexts   = entryList{name: "stop", object: always(340), str: always(340)}
	chatLists   = []entryList{
		{name: "messages", object: [3]int64{275, 440, 540}},
		{name: "tools", object: always(290)},
		{name: "tool_calls", object: always(290)},
		chatContent,
		stopTexts,
	}

	// entryLists are the lists of each route's body, by the names of their keys.
	entryLists = map[string][]entryList{
		"/v1/chat/completions": chatLists,
		"/v1/batches":          append([]entryList{{name: "requests", object: always(390)}}, chatLists...),
		"/v1/messages": {
			{name: "messages", object: [3]int64{690, 920, 920}},
			{name: "tools", object: always(460)},
			{name: "content", object: [3]int64{470, 490, 500}, str: [3]int64{470, 490, 500}},
			{name: "stop_sequences", object: always(340), str: always(340)},
		},
		"/v1/responses": {
			{name: "input", object: [3]int64{450, 880, 1500}},
			chatContent,
		},
		"/v1/embeddings": {
			{name: "input", object: always(320), str: [3]int64{500, 705, 1575}, number: always(320)},
		},
		"/v1/completions": {
			{name: "prompt", object: always(510), str: [3]int64{510, 510, 1575}, number: always(320)},
			stopTexts,
		},
		GenAIRoot: {
			{name: "parts", object: [3]int64{260, 260, 630}},
			{name: "contents", object: always(100)},
		},
	}
)

// entryCount is how many entries the lists of a body have. The place after the last
// list is for all others, which are kept as the text they came in.
type entryCount struct {
	lists                 []entryList
	objects, strs, number [8]int64
	keys                  int64
}

// memory is what the entries cost once they are decoded, and which list costs most.
func (c *entryCount) memory(checks CallerChecks) (total int64, most entryList, entries, each int64) {
	total = c.keys * keyMemory
	var highest int64
	for i := range len(c.lists) + 1 {
		var l entryList
		if i < len(c.lists) {
			l = c.lists[i]
		}
		cost := c.objects[i]*max(l.object[checks], leastMemory) + c.strs[i]*max(l.str[checks], leastMemory) + c.number[i]*l.number[checks]
		total += cost
		if n := c.objects[i] + c.strs[i] + c.number[i]; cost > highest && l.name != "" {
			highest, most, entries, each = cost, l, n, cost/n
		}
	}
	return total, most, entries, each
}

// inObject stands for an open object where an open list has its number.
const inObject = -1

// countEntries counts the entries of the lists of a JSON body in one pass, without
// decoding it. What is no valid JSON gets some count: its handler refuses it.
func countEntries(lists []entryList, body []byte) *entryCount {
	c := &entryCount{lists: lists}
	var open []int
	var text []byte // the last string
	afterKey := false
	for i := 0; i < len(body); i++ {
		in := inObject
		if len(open) > 0 {
			in = open[len(open)-1]
		}
		switch b := body[i]; b {
		case ' ', '\t', '\r', '\n', ',':
		case '"':
			start := i + 1
			i = stringEnd(body, start)
			text, afterKey = body[start:i], false
			if in != inObject {
				c.strs[in]++
			}
		case ':':
			c.keys++
			afterKey = true
		case '{', '[':
			if in != inObject {
				c.objects[in]++
			}
			if len(open) > 10000 {
				return c // deeper than a decoder reads
			}
			level := inObject
			if b == '[' {
				switch {
				case in != inObject:
					level = in
				case afterKey:
					level = listNamed(lists, text)
				default:
					level = len(lists)
				}
			}
			open, afterKey = append(open, level), false
		case '}', ']':
			open, afterKey = open[:max(len(open)-1, 0)], false
		default:
			if in != inObject {
				if b == 'n' {
					c.objects[in]++ // null is a whole entry
				} else {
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
