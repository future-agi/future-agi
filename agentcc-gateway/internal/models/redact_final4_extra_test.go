package models

import (
	"encoding/json"
	"strings"
	"testing"
)

// Every captured Extra value, under any key, loses its URL credentials when
// marshalled; a credential-free value is written byte for byte.
func TestRedactFinal4ExtraMergeAnyKey(t *testing.T) {
	extra := map[string]json.RawMessage{
		"Error":                                  json.RawMessage(`{"message":"https://provider.invalid/?key=SYNTHF4XU1","code":5}`),
		"errors":                                 json.RawMessage(`["https://u:SYNTHF4XU2@provider.invalid/"]`),
		"error_message":                          json.RawMessage(`"https://provider.invalid/?sig=SYNTHF4XU3"`),
		"citations":                              json.RawMessage(`["https://provider.invalid/doc?page=2"]`),
		"https://u:SYNTHF4XU4@provider.invalid/": json.RawMessage(`1`),
	}
	out, err := json.Marshal(ChatCompletionResponse{ID: "id1", Extra: extra})
	if err != nil {
		t.Fatal(err)
	}
	chunk, err := json.Marshal(StreamChunk{ID: "c1", Extra: extra})
	if err != nil {
		t.Fatal(err)
	}
	for _, s := range []string{string(out), string(chunk)} {
		for _, secret := range []string{"SYNTHF4XU1", "SYNTHF4XU2", "SYNTHF4XU3", "SYNTHF4XU4"} {
			if strings.Contains(s, secret) {
				t.Errorf("credential %s in marshalled output: %s", secret, s)
			}
		}
		if !strings.Contains(s, `"citations":["https://provider.invalid/doc?page=2"]`) {
			t.Errorf("citations changed: %s", s)
		}
		if !strings.Contains(s, `"code":5`) {
			t.Errorf("non-credential bytes changed: %s", s)
		}
	}
	if string(extra["Error"]) != `{"message":"https://provider.invalid/?key=SYNTHF4XU1","code":5}` {
		t.Errorf("marshal mutated the captured Extra")
	}
}
