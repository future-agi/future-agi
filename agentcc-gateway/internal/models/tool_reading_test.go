package models

import (
	"encoding/json"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/testutil/toolentries"
)

// An entry that goes on with the caller's bytes is what they say under the exact names of
// its members, and goes on as it came. A plain function is written by the gateway.
func TestAToolIsWhatItsBytesSay(t *testing.T) {
	for _, entry := range toolentries.Entries() {
		var tool Tool
		if err := json.Unmarshal([]byte(entry), &tool); err != nil {
			t.Fatal(entry, err)
		}
		sent, err := json.Marshal(tool)
		if err != nil || len(tool.Raw) > 0 && string(sent) != entry {
			t.Fatalf("%s is sent as %s (%v)", entry, sent, err)
		}
		exact, _ := toolentries.Read(sent, true, true)
		if exact.Name == exact.Type && exact.Name != "" { // named by its type, or by its only member
			if got := tool.Capability(); got != exact.Name {
				t.Errorf("%s is %q, want %q", sent, got, exact.Name)
			}
		} else if tool.Type != exact.Type || tool.OwnName() != exact.Name {
			t.Errorf("%s is %q %q, want %+v", sent, tool.Type, tool.OwnName(), exact)
		}
	}
}

func TestTheReadingsOfATool(t *testing.T) {
	names := func(tools []Tool) (names []string) {
		for _, tool := range tools {
			names = append(names, tool.Type+" "+tool.OwnName())
		}
		return names
	}
	for entry, want := range map[string]struct {
		readings []string
		repeats  bool
	}{
		`{"type":"function","function":{"name":"a","Name":"b"}}`:                                   {[]string{"function b"}, false},
		`{"type":"custom","custom":{"name":"a"}}`:                                                  {[]string{"custom a"}, false},
		`{"type":"custom","custom":{"name":"a","Format":{"Name":1,"name":2}}}`:                     {[]string{"custom a"}, false},
		`{"type":"web_search","max_uses":2}`:                                                       {[]string{"web_search "}, false},
		`{"type":"builtin_function","function":{"name":"a","Name":"b"}}`:                           {[]string{"builtin_function a", "builtin_function b"}, true},
		`{"type":"custom","Type":"builtin_function","custom":{"name":"a"}}`:                        {[]string{"custom a", "builtin_function "}, true},
		`{"type":"custom","custom":{"name":"a"},"Custom":{"name":"b"}}`:                            {[]string{"custom a", "custom b"}, true},
		`{"type":"custom","type":"custom","name":"a"}`:                                             {[]string{"custom a"}, true},
		`{"type":"custom","Custom":{"name":"b"},"name":"a"}`:                                       {[]string{"custom a", "custom b"}, false},
		`{"Type":"custom","custom":{"Name":"a"}}`:                                                  {[]string{" ", "custom a"}, false},
		`{"type":"web_search","filters":{"a":1,"A":2}}`:                                            {[]string{"web_search "}, false},
		`{"type":"web_search","max_uses":1,"Max_Uses":2}`:                                          {[]string{"web_search "}, true},
		"{\"type\":\"builtin_function\",\"function\":{\"name\":\"a\"},\"\u017fome\":1,\"some\":2}": {[]string{"builtin_function a"}, true},
	} {
		var tool Tool
		if err := json.Unmarshal([]byte(entry), &tool); err != nil {
			t.Fatal(entry, err)
		}
		if got := names(tool.Readings()); !slices.Equal(got, want.readings) || tool.RepeatsAMember() != want.repeats {
			t.Errorf("%s: %q, repeats %t; want %+v", entry, got, tool.RepeatsAMember(), want)
		}
	}
}
