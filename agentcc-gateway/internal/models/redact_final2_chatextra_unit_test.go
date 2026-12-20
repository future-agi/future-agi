package models

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestRedactFinal2ExtraValue(t *testing.T) {
	cases := []struct{ name, in, want string }{
		{"no credential kept", `{"message":"see https://provider.invalid/status","code":5}`, `{"message":"see https://provider.invalid/status","code":5}`},
		{"number kept", `42`, `42`},
		{"null kept", `null`, `null`},
		{"key query", `"x https://provider.invalid/a?key=SYNTHU1 y"`, `"x https://provider.invalid/a?key=REDACTED y"`},
		{"userinfo in nested", `{"a":[1,{"b":"https://u:SYNTHU2@provider.invalid/"}],"c":true}`, `{"a":[1,{"b":"https://u:REDACTED@provider.invalid/"}],"c":true}`},
		{"user-only token", `"https://SYNTHU3@provider.invalid/v1"`, `"https://REDACTED@provider.invalid/v1"`},
		{"escaped slashes", `"https:\/\/provider.invalid\/d?sig=SYNTHU4"`, `"https://provider.invalid/d?sig=REDACTED"`},
		{"second param", `"https://provider.invalid/d?x=1&access_token=SYNTHU5"`, `"https://provider.invalid/d?x=1&access_token=REDACTED"`},
		{"quote escapes kept around", `{"m":"say \"hi\"","n":"https://provider.invalid/?api_key=SYNTHU6"}`, `{"m":"say \"hi\"","n":"https://provider.invalid/?api_key=REDACTED"}`},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := string(redactExtraValue(json.RawMessage(tc.in)))
			if got != tc.want {
				t.Errorf("got %s want %s", got, tc.want)
			}
		})
	}
	bad := string(redactExtraValue(json.RawMessage(`"https://provider.invalid/c?key=SYNTHU7%zz"`)))
	if strings.Contains(bad, "SYNTHU7") {
		t.Errorf("bad escape leaked: %s", bad)
	}
}

func TestRedactFinal2MergeExtraOnlyErrorKeys(t *testing.T) {
	resp := ChatCompletionResponse{ID: "id1", Extra: map[string]json.RawMessage{
		"error":      json.RawMessage(`{"message":"https://provider.invalid/?key=SYNTHU8"}`),
		"last_error": json.RawMessage(`"https://provider.invalid/?sig=SYNTHU9"`),
		"citations":  json.RawMessage(`["https://provider.invalid/doc?page=2"]`),
	}}
	out, err := json.Marshal(resp)
	if err != nil {
		t.Fatal(err)
	}
	s := string(out)
	if strings.Contains(s, "SYNTHU8") || strings.Contains(s, "SYNTHU9") {
		t.Errorf("credential in marshalled response: %s", s)
	}
	if !strings.Contains(s, `"citations":["https://provider.invalid/doc?page=2"]`) {
		t.Errorf("citations changed: %s", s)
	}
	if string(resp.Extra["error"]) != `{"message":"https://provider.invalid/?key=SYNTHU8"}` {
		t.Errorf("marshal mutated the response's Extra")
	}
	chunk := StreamChunk{ID: "c1", Extra: map[string]json.RawMessage{"detail": json.RawMessage(`"https://u:SYNTHU10@provider.invalid/"`)}}
	out, err = json.Marshal(chunk)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(out), "SYNTHU10") {
		t.Errorf("credential in marshalled chunk: %s", out)
	}
}
