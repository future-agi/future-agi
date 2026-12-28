package anthropic

import (
	"bytes"
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// withToolSchemas is a request of the Messages API that is passed on, with a schema for
// each function of the caller that has none (models.FunctionSchema). Anthropic refuses the
// whole request for one of those. Its own tools have a type and no schema: they stay, as
// does every other byte of the body. Every passed-on request comes here, so the body is
// walked over and only a tool that lacks its schema is decoded.
func withToolSchemas(body []byte) []byte {
	var out []byte
	done := 0 // so much of body is in out
	whole := eachMember(body, 0, func(key []byte, from, to int) {
		if string(key) != "tools" || body[from] != '[' {
			return
		}
		for at := pastSpace(body, from+1); at < to && body[at] == '{'; {
			end := pastValue(body, at)
			if end < 0 {
				return
			}
			if tool := toolWithSchema(body[at:end]); tool != nil {
				out = append(append(out, body[done:at]...), tool...)
				done = end
			}
			if at = pastSpace(body, end); at < to && body[at] == ',' {
				at = pastSpace(body, at+1)
			}
		}
	})
	if !whole || done == 0 {
		return body
	}
	return append(out, body[done:]...)
}

// toolWithSchema is tool with the schema that it lacks, or nil when it lacks none.
func toolWithSchema(tool []byte) []byte {
	var kind, given []byte
	eachMember(tool, 0, func(key []byte, from, to int) {
		switch string(key) {
		case "type":
			kind = tool[from:to]
		case "input_schema":
			given = tool[from:to]
		}
	})
	if kind != nil && string(kind) != `"custom"` || given != nil && bytes.Equal(models.FunctionSchema(given, nil), given) {
		return nil
	}
	var fields map[string]json.RawMessage
	if json.Unmarshal(tool, &fields) != nil {
		return nil
	}
	if kind := fields["type"]; kind != nil && string(kind) != `"custom"` {
		return nil // the key was written in another way
	}
	var strict *bool
	_ = json.Unmarshal(fields["strict"], &strict)
	fields["input_schema"] = models.FunctionSchema(fields["input_schema"], strict)
	changed, err := json.Marshal(fields)
	if err != nil {
		return nil
	}
	return changed
}

// eachMember calls f with the key of each member of the JSON object at from and with the
// place of its value. It is false when no whole object stands there.
func eachMember(b []byte, from int, f func(key []byte, from, to int)) bool {
	at := pastSpace(b, from)
	if at == len(b) || b[at] != '{' {
		return false
	}
	for at = pastSpace(b, at+1); at < len(b) && b[at] == '"'; {
		end := pastValue(b, at)
		if end < 0 {
			return false
		}
		key := b[at+1 : end-1]
		if at = pastSpace(b, end); at == len(b) || b[at] != ':' {
			return false
		}
		at = pastSpace(b, at+1)
		if end = pastValue(b, at); end < 0 {
			return false
		}
		f(key, at, end)
		if at = pastSpace(b, end); at < len(b) && b[at] == ',' {
			at = pastSpace(b, at+1)
		}
	}
	return at < len(b) && b[at] == '}'
}

func pastSpace(b []byte, at int) int {
	for at < len(b) && (b[at] == ' ' || b[at] == '\n' || b[at] == '\t' || b[at] == '\r') {
		at++
	}
	return at
}

// pastValue is the place after the JSON value at at, or -1 when none ends there. It does
// not check what stands in the value.
func pastValue(b []byte, at int) int {
	for open := 0; at < len(b); {
		switch b[at] {
		case '"':
			for at++; ; at++ {
				next := bytes.IndexByte(b[at:], '"')
				if next < 0 {
					return -1
				}
				at += next
				slashes := 0
				for b[at-1-slashes] == '\\' {
					slashes++
				}
				if slashes%2 == 0 {
					break
				}
			}
			at++
		case '{', '[':
			open++
			at++
			continue
		case '}', ']':
			if open--; open < 0 {
				return -1
			}
			at++
		case ',', ':', ' ', '\n', '\t', '\r':
			if open == 0 {
				return -1
			}
			at++
			continue
		default:
			for at++; at < len(b) && bytes.IndexByte([]byte(",:]} \n\t\r"), b[at]) < 0; at++ {
			}
		}
		if open == 0 {
			return at
		}
	}
	return -1
}
