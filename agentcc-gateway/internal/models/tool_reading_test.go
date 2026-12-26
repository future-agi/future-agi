package models

import (
	"encoding/json"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/testutil/toolentries"
)

// The first reading of an entry that goes on with the caller's bytes is what they say under
// the exact names of its members. A plain function is written by the gateway.
func TestAToolIsWhatItsBytesSay(t *testing.T) {
	for _, entry := range toolentries.Entries() {
		var kept Tool
		if err := json.Unmarshal([]byte(entry), &kept); err != nil {
			t.Fatal(entry, err)
		}
		sent, err := json.Marshal(kept)
		if err != nil || len(kept.Raw) > 0 && string(sent) != entry {
			t.Fatalf("%s is sent as %s (%v)", entry, sent, err)
		}
		readings, _ := kept.Readings()
		tool := readings[0]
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
		readings, clear := tool.Readings()
		if got := names(readings); !slices.Equal(got, want.readings) || clear == want.repeats {
			t.Errorf("%s: %q, clear %t; want %+v", entry, got, clear, want)
		}
	}
}

// Names are folded as encoding/json does it, which strings.EqualFold tells.
func TestFoldedNames(t *testing.T) {
	names := []string{"type", "Type", "TYPE", "typ\u00e9", "TYP\u00c9", "custom", "cu\u017ftom", "CUSTOM", "kind", "\u212aind", "\u0131d", "id", "ID", "\u0130d", "\u03c3", "\u03c2", "\u03a3", "\u00df", "ss", "\u1e9e", "", "\ufffd"}
	for _, a := range names {
		for _, b := range names {
			if (foldName(a) == foldName(b)) != strings.EqualFold(a, b) {
				t.Errorf("%q and %q: folded %q and %q", a, b, foldName(a), foldName(b))
			}
		}
	}
}

func TestAnEntryWithManyMembers(t *testing.T) {
	for n, want := range map[int]bool{MaxToolMembers - 2: true, MaxToolMembers - 1: false, 200_000: false} {
		for _, entry := range []string{toolentries.Large(n), strings.Replace(toolentries.Large(n-1), `{"type":"custom","custom":{"name":"get_weather"}`, `{"type":"custom","custom":{"name":"get_weather","a":1,"b":1`, 1) + "}"} {
			tool := Tool{Raw: json.RawMessage(entry), Type: ToolTypeCustom}
			started := time.Now()
			readings, clear := tool.Readings()
			if took := time.Since(started); clear != want || len(readings) != 1 || took > 20*time.Second {
				t.Errorf("%d more members: clear %t, %d readings, after %s", n, clear, len(readings), took)
			}
		}
	}
}
