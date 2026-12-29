package restmcp

import (
	"encoding/json"
	"testing"
)

// A caller's value for a const input is compared with the const exactly
// (numbers as exact decimals, never as float64), and a value that is equal
// is sent as the caller gave it, so the vendor never gets a value other
// than the one the call (and an approval of it) carries.
func TestConstInputIsComparedExactly(t *testing.T) {
	for _, tc := range []struct {
		name, property, value, body string
		reject                      bool
	}{
		{"integer past float precision", `{"type":"integer","const":9007199254740993}`, "9007199254740992", "", true},
		{"integer equal", `{"type":"integer","const":9007199254740993}`, "9007199254740993", "9007199254740993", false},
		{"decimal past float precision", `{"type":"number","const":0.10000000000000000001}`, "0.1", "", true},
		{"equal number spelled otherwise", `{"type":"number","const":1.5}`, "1.50", "1.50", false},
		{"string", `{"type":"string","const":"v1"}`, `"v2"`, "", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tool := scalarValidationTool(t, tc.property, true)
			req, err := tool.buildRequest(map[string]json.RawMessage{"body": json.RawMessage(tc.value)})
			if (err != nil) != tc.reject {
				t.Fatalf("error=%v, reject=%v", err, tc.reject)
			}
			if err == nil && string(req.body) != tc.body {
				t.Fatalf("body=%s, want %s", req.body, tc.body)
			}
		})
	}
}
