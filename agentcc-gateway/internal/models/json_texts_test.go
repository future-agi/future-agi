package models

import (
	"encoding/json"
	"fmt"
	"slices"
	"testing"
)

func TestWalkTexts(t *testing.T) {
	data := []byte(` { "a" : [ "x" , 1, {"b\u0062": "y\n"}, [], null ], "c": {"d": {"e": "z"}, "f": true}, "g": "" } `)
	var got []string
	name := func(in string, decoded []byte) string {
		got = append(got, "name "+string(decoded))
		return in + "/" + string(decoded)
	}
	WalkTexts(data, "", name, func(in string, decoded []byte, start, end int) {
		var read string
		if err := json.Unmarshal(data[start:end], &read); err != nil || read != string(decoded) {
			t.Errorf("%q is at %q", decoded, data[start:end])
		}
		got = append(got, fmt.Sprintf("%s %q", in, decoded))
	})
	if want := []string{"name a", `/a "x"`, "name bb", `/a/bb "y\n"`, "name c", "name d", "name e", `/c/d/e "z"`, "name f", "name g", `/g ""`}; !slices.Equal(got, want) {
		t.Errorf("%q", got)
	}
	for _, data := range []string{``, ` `, `1`, `null`, `[]`, `{}`, `[{},[]]`} {
		WalkTexts([]byte(data), 0, func(int, []byte) int { t.Errorf("%q has a name", data); return 0 }, func(int, []byte, int, int) { t.Errorf("%q has a text", data) })
	}
}
