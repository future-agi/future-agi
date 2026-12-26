package gemini

import (
	"encoding/json"
	"testing"
)

// A tool that worked often has an "error" beside its result that says nothing.
func TestOnlyAnErrorThatSaysSomethingIsOne(t *testing.T) {
	for response, want := range map[string]bool{
		`{"error":"no such file"}`:                         true,
		`{"error":{"code":404,"message":"no such file"}}`:  true,
		`{"error":["no such file"]}`:                       true,
		`{"error":true}`:                                   true,
		`{"error":"no such file","output":null}`:           true,
		`{"error":"no such file","stdout":"","ok":false}`:  true,
		`{"result":42,"error":""}`:                         false,
		`{"stdout":"all 12 tests passed","error":[]}`:      false,
		`{"rows":[1],"error":{}}`:                          false,
		`{"result":"done","error":false}`:                  false,
		`{"exit_code":0,"stdout":"ok","error":0}`:          false,
		`{"result":"done","error":null}`:                   false,
		`{"error":""}`:                                     false,
		`{"error":" "}`:                                    false,
		`{"error":{"code":0,"message":""}}`:                false,
		`{"error":[null]}`:                                 false,
		`{"result":"done","error":"one row was left out"}`: false,
		`{"output":"done","error":"one row was left out"}`: false,
		`{"output":"done"}`:                                false,
		`{}`:                                               false,
		`"error"`:                                          false,
		`null`:                                             false,
		``:                                                 false,
	} {
		if got := responseIsError(json.RawMessage(response)); got != want {
			t.Errorf("%s: failed = %t, want %t", response, got, want)
		}
	}
}
