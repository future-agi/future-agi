package models

import (
	"encoding/json"
	"reflect"
	"testing"
)

func TestFieldValue(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{` { "a" : 1, "metadata" : {"x": [1, 2]} , "b":2}`, `{"x": [1, 2]}`},
		{`{"metadata":1,"Metadata":2}`, `1`},
		{`{"Metadata":2,"metadata":1}`, `1`},
		{`{"metadata":1,"met\u0061data":3,"METADATA":2}`, `3`},
		{`{"METADATA":1,"Metadata":2}`, `2`},
		{`{"metadata":null,"Metadata":2}`, `null`},
		{`{"a":{"metadata":1},"b":["metadata"],"c":"metadata"}`, ``},
		{`{}`, ``}, {`[{"metadata":1}]`, ``}, {`null`, ``}, {``, ``},
	} {
		got := FieldValue([]byte(tc.in), "metadata")
		if string(got) != tc.want {
			t.Errorf("%s: got %s, want %s", tc.in, got, tc.want)
		}
		// The value that is read is the value that is sent.
		if len(tc.in) > 0 {
			var sent map[string]json.RawMessage
			_ = json.Unmarshal(OneKeyPerField([]byte(tc.in), &KeyShape{Fields: []string{"metadata"}, OnlyFields: true}), &sent)
			if string(sent["metadata"]) != string(got) {
				t.Errorf("%s: %s is sent, %s is read", tc.in, sent["metadata"], got)
			}
		}
	}
	if got := FieldValue([]byte(`{"\u017fession_id":"s"}`), "session_id"); string(got) != `"s"` {
		t.Errorf("long s: got %s", got)
	}
}

func TestChatFieldsHaveOneSpelling(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{`"metadata":{"a":1},"background":true,"session_id":"s"`, `"background":true,"metadata":{"a":1},"session_id":"s"`},
		{`"Metadata":{"a":1}`, `"metadata":{"a":1}`},
		{`"Metadata":{"a":1},"METADATA":{"a":2}`, `"metadata":{"a":2}`},
		{`"metadata":{"a":1},"Metadata":{"a":2}`, `"metadata":{"a":1}`},
		{`"Metadata":{"a":2},"metadata":{"a":1}`, `"metadata":{"a":1}`},
		{`"stream":true,"Stream":false`, `"stream":true`},
		{`"Stream":true,"Background":true,"\u017fession_id":"s","bac\u212aground":true`, ``},
		{`"Other":1,"other":2`, `"Other":1,"other":2`},
	} {
		var req ChatCompletionRequest
		if err := json.Unmarshal([]byte(`{"model":"m","messages":[],`+tc.in+`}`), &req); err != nil {
			t.Fatalf("%s: %v", tc.in, err)
		}
		if req.Extra != nil && len(req.Extra) == 0 {
			t.Errorf("%s: Extra is empty, want nil", tc.in)
		}
		sent, err := json.Marshal(req)
		if err != nil {
			t.Fatal(err)
		}
		want := `{"model":"m","messages":[]}`
		if tc.want != "" {
			want = `{"model":"m","messages":[],` + tc.want + `}`
		}
		if !sameJSON(t, sent, []byte(want)) {
			t.Errorf("%s: sent %s, want %s", tc.in, sent, want)
		}
	}
	var req ChatCompletionRequest
	if err := json.Unmarshal([]byte(`{"model":"m","messages":[],"Stream":"yes"}`), &req); err == nil {
		t.Error("a stream that is not a boolean is refused in every spelling")
	}
}

func sameJSON(t *testing.T, a, b []byte) bool {
	t.Helper()
	var x, y any
	if err := json.Unmarshal(a, &x); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(b, &y); err != nil {
		t.Fatal(err)
	}
	return reflect.DeepEqual(x, y)
}
