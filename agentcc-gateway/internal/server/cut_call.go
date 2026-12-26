package server

import (
	"encoding/json"
	"slices"
	"strings"
)

// closedJSON is the arguments of a call that was cut off as JSON again: what is open is
// closed, so the checks read the texts that came with their escapes decoded. Arguments
// that are whole, or are no JSON, stay as they are.
func closedJSON(arguments string) string {
	if !strings.HasPrefix(strings.TrimLeft(arguments, " \t\r\n"), "{") || json.Valid([]byte(arguments)) {
		return arguments
	}
	var open []byte // what closes the brackets that are open
	text, escaped, escape := false, false, 0
	for i := range len(arguments) {
		switch c := arguments[i]; {
		case escaped:
			escaped = false
		case text && c == '\\':
			escaped, escape = true, i
		case c == '"':
			text = !text
		case text:
		case c == '{':
			open = append(open, '}')
		case c == '[':
			open = append(open, ']')
		case c == '}' || c == ']':
			if len(open) == 0 || open[len(open)-1] != c {
				return arguments
			}
			open = open[:len(open)-1]
		}
	}
	head := arguments
	if text {
		if escaped || escape > 0 && strings.HasPrefix(arguments[escape:], `\u`) && len(arguments)-escape < len(`\u0000`) {
			head = head[:escape] // half an escape
		}
		head += `"`
	}
	slices.Reverse(open)
	for _, head := range []string{head, strings.TrimRight(head, " \t\r\n,"), strings.TrimRight(head, "+-.eE"), strings.TrimRight(head, "abcdefghijklmnopqrstuvwxyz")} {
		for _, value := range []string{"", ":null", "null"} { // after a value, a key, a colon
			if whole := head + value + string(open); json.Valid([]byte(whole)) {
				return whole
			}
		}
	}
	return arguments
}
