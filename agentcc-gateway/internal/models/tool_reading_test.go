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
		readings, _ := new(ToolReader).Read(kept)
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
	names := func(tools []ToolReading) (names []string) {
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
		readings, clear := new(ToolReader).Read(tool)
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
			readings, clear := new(ToolReader).Read(tool)
			if took := time.Since(started); clear != want || len(readings) != 1 || took > 20*time.Second {
				t.Errorf("%d more members: clear %t, %d readings, after %s", n, clear, len(readings), took)
			}
		}
	}
}

// Values and names are what encoding/json reads, wherever white space and escapes are.
func TestTheMembersOfAnEntry(t *testing.T) {
	for _, entry := range append(toolentries.Entries(),
		"{ \"type\" :\n\"custom\" ,\t\"custom\" : { \"name\" : \"a\" , \"format\" : [ 1 , { \"a\" : \"}\" } ] } }",
		`{"\u0074ype":"custom","\u0063ustom":{"n\u0061me":"a\"}","x":"\\"},"y":"\\\"{"}`,
		`{"a":[],"b":{},"c":"","d":null,"e":-1.5e3,"f":[[],{"g":[{}]}]}`, `{}`, `{"":1}`, `{"\u00e9":1,"é":2,"a\/b":3}`,
	) {
		members, err := objectMembers([]byte(entry))
		read, more := readObject(json.RawMessage(entry), len(members))
		if err != nil || more || len(read) != len(members) {
			t.Fatalf("%s: %d members, more %t, want %d (%v)", entry, len(read), more, len(members), err)
		}
		for i, m := range read {
			if m.name != members[i].key || string(m.value) != string(members[i].value) {
				t.Errorf("%s: %q is %s, want %q %s", entry, m.name, m.value, members[i].key, members[i].value)
			}
		}
	}
}

// A rule asks a reading for its names without reading the entry again.
func TestTheNamesOfAReading(t *testing.T) {
	for _, entry := range []string{`{"type":"custom","custom":{"name":"a"},"name":"b"}`, `{"Type":"custom","custom":{"name":"a"}}`, `{"google_search":{}}`, `{"type":"function","function":{"name":"a"}}`, `{"type":"custom","name":"a"}`} {
		var tool Tool
		if err := json.Unmarshal([]byte(entry), &tool); err != nil {
			t.Fatal(err)
		}
		readings, _ := new(ToolReader).Read(tool)
		for _, read := range readings {
			if n := testing.AllocsPerRun(10, func() {
				_, _, _, _ = read.Capability(), read.OwnName(), read.ContradictsItsType(), read.NamesBuiltinCapability()
			}); n != 0 {
				t.Errorf("%s: %v allocations", entry, n)
			}
		}
	}
}

// All entries of a request count together, and those of a list in Extra as well.
func TestTheLimitOfAllEntries(t *testing.T) {
	var reader ToolReader
	tool := Tool{Type: ToolTypeCustom, Raw: json.RawMessage(`{"type":"custom","custom":{"name":"a"}}`)} // 5: itself, its part and three members
	for i := range MaxToolsMembers/5 + 3 {
		readings, clear := reader.Read(tool)
		if clear != (i < MaxToolsMembers/5) || len(readings) != 1 || clear && readings[0].OwnName() != "a" {
			t.Fatalf("entry %d: clear %t, %+v", i, clear, readings)
		}
	}
	for _, raw := range []string{`null`, `{}`} {
		reader = ToolReader{}
		for i := range MaxToolsMembers + 3 {
			if _, clear := reader.Read(Tool{Raw: json.RawMessage(raw)}); clear != (i < MaxToolsMembers) {
				t.Fatalf("%s, entry %d: clear %t", raw, i, clear)
			}
		}
	}
	if _, clear := reader.Read(Tool{Type: "function", Function: ToolFunction{Name: "a"}}); !clear {
		t.Error("a plain function counts")
	}
	for _, key := range []string{"functions", "Functions", "Tools"} {
		for n, want := range map[int]bool{MaxToolsMembers / 2: true, MaxToolsMembers/2 + 1: false} {
			entry := `{"name":"a"},`
			if key == "Tools" {
				entry = `{"google_search":{}},`
			}
			req := &ChatCompletionRequest{Extra: map[string]json.RawMessage{key: json.RawMessage("[" + strings.TrimSuffix(strings.Repeat(entry, n), ",") + "]")}}
			if tools, ok := new(ToolReader).Offered(req); ok != want || ok && len(tools) != n {
				t.Errorf("%d in %s: %d, %t", n, key, len(tools), ok)
			}
		}
	}
}

// The bytes of a reading in other letters are what a provider reads that takes any letters.
func TestTheBytesOfAReading(t *testing.T) {
	for entry, want := range map[string]string{
		`{"Type":"custom","Custom":{"Name":"a","format":{"Type":"text"}},"Max":[1, 2]}`:   `{"type":"custom","custom":{"name":"a","format":{"Type":"text"}},"Max":[1, 2]}`,
		`{"type":"builtin_function","FUNCTION":{"Name":"a","Description":"b","Max":"c"}}`: `{"type":"builtin_function","function":{"name":"a","description":"b","Max":"c"}}`,
	} {
		readings, clear := new(ToolReader).Read(Tool{Raw: json.RawMessage(entry), Type: ToolTypeCustom})
		if !clear || len(readings) != 2 || string(readings[0].Raw) != entry || string(readings[1].Raw) != want {
			t.Errorf("clear %t: %+v", clear, readings)
		}
	}
}
