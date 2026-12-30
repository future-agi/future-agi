package common

import (
	"fmt"
	"testing"
)

func TestCallInputs(t *testing.T) {
	for _, tc := range []struct {
		name, finish string
		pieces       []string // of each call
		want         []int
	}{
		{"no call", "stop", nil, nil},
		{"none has arguments", "tool_calls", []string{"", ""}, []int{0, 1}},
		{"one has", "tool_calls", []string{`{"a":1}`, "", "{}"}, []int{1}},
		{"the last may be cut", "length", []string{"", ""}, []int{0}},
		{"the last may be cut by a filter", "content_filter", []string{""}, nil},
		{"the arguments began", "length", []string{`{"a`}, nil},
	} {
		var calls CallInputs
		for i, piece := range tc.pieces {
			calls.Begins()
			calls.Reads(i, "")
			calls.Reads(i, piece)
		}
		var got []int
		for _, call := range calls.Empty(tc.finish) {
			if call.Function.Arguments != "{}" || call.Function.Name != "" || call.ID != "" {
				t.Errorf("%s: %+v", tc.name, call)
			}
			got = append(got, call.Index)
		}
		if fmt.Sprint(got) != fmt.Sprint(tc.want) {
			t.Errorf("%s: calls %v, want %v", tc.name, got, tc.want)
		}
		if again := calls.Empty("tool_calls"); again != nil {
			t.Errorf("%s: said twice: %+v", tc.name, again)
		}
	}
	var none CallInputs
	none.Reads(0, "{}") // a piece of a call that never began
}
