package adapter

import (
	"encoding/json"
	"fmt"
	"math"
	"strings"
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

const privatePath = "/Users/example/private/notes.md"

// splitAttrs runs Split over the attributes build puts in a new map.
func splitAttrs(build func(pcommon.Map)) (map[string]string, map[string]any) {
	attrs := pcommon.NewMap()
	build(attrs)
	attrsString := map[string]string{}
	overflow := map[string]any{}
	Split(attrs, attrsString, map[string]float64{}, map[string]uint8{}, overflow)
	return attrsString, overflow
}

func assertNoPath(t *testing.T, attrsString map[string]string, overflow map[string]any) {
	t.Helper()
	if strings.Contains(fmt.Sprint(attrsString, overflow), privatePath) {
		t.Fatalf("a file path was kept: %v %v", attrsString, overflow)
	}
}

func TestSplitChecksEvalAttributesTextForFileEvidence(t *testing.T) {
	text := `{"fi.skill.files_read.ordinal": [1], "fi.skill.files_read.path": "` +
		privatePath + `", "normal": "kept"}`
	attrsString, overflow := splitAttrs(func(m pcommon.Map) { m.PutStr("eval_attributes", text) })
	want := `{"fi.skill.files_read.ordinal":[1],"normal":"kept"}`
	if got := attrsString["eval_attributes"]; got != want {
		t.Fatalf("eval_attributes = %q, want %q", got, want)
	}
	assertNoPath(t, attrsString, overflow)
}

func TestSplitKeepsHolderTextWithoutTheNamespaceAsSent(t *testing.T) {
	for _, text := range []string{"a plain note", `{"normal":  "kept"}`} {
		attrsString, _ := splitAttrs(func(m pcommon.Map) { m.PutStr("eval_attributes", text) })
		if got := attrsString["eval_attributes"]; got != text {
			t.Errorf("eval_attributes = %q, want %q as sent", got, text)
		}
	}
}

func TestSplitChecksContainerTextAndMapsForFileEvidence(t *testing.T) {
	attrsString, overflow := splitAttrs(func(m pcommon.Map) {
		m.PutStr("fi.skill", `{"files_read": {"path": "`+privatePath+`"}, "other": 1}`)
		skill := m.PutEmptyMap("fi").PutEmptyMap("skill")
		skill.PutEmptyMap("files_read").PutStr("path", privatePath)
		skill.PutStr("load", "kept")
	})
	if got, want := attrsString["fi.skill"], `{"other":1}`; got != want {
		t.Errorf("fi.skill = %q, want %q", got, want)
	}
	if got, want := fmt.Sprint(overflow["fi"]), "map[skill:map[load:kept]]"; got != want {
		t.Errorf("fi = %s, want %s", got, want)
	}
	assertNoPath(t, attrsString, overflow)
}

func TestSplitDropsUnreadHolderTextWithAnEscapedMark(t *testing.T) {
	// Cut short, so it does not read as an object; the mark's "_" is written
	// as a JSON unicode escape, split into two literals here.
	text := `{"fi.skill.files` + `\` + `u005fread.path": "` + privatePath
	attrsString, overflow := splitAttrs(func(m pcommon.Map) { m.PutStr("eval_attributes", text) })
	if got, ok := attrsString["eval_attributes"]; ok {
		t.Fatalf("unread text naming the namespace was kept: %q", got)
	}
	assertNoPath(t, attrsString, overflow)
}

func TestSplitMatchesHolderTextKeysAsStored(t *testing.T) {
	// An escaped NUL character splits the key; the Postgres copy drops it.
	text := `{"fi.skill.files\u0000_read.path": "` + privatePath + `", "normal": "kept"}`
	attrsString, overflow := splitAttrs(func(m pcommon.Map) { m.PutStr("eval_attributes", text) })
	if got, want := attrsString["eval_attributes"], `{"normal":"kept"}`; got != want {
		t.Fatalf("eval_attributes = %q, want %q", got, want)
	}
	assertNoPath(t, attrsString, overflow)
}

func TestSplitStoresACleanedContainerHoldingANonFiniteValue(t *testing.T) {
	_, overflow := splitAttrs(func(m pcommon.Map) {
		skill := m.PutEmptyMap("fi").PutEmptyMap("skill")
		skill.PutEmptyMap("files_read").PutStr("path", privatePath)
		skill.PutDouble("score", math.NaN())
	})
	// The row's overflow still encodes: the value stays text, as it does
	// anywhere else in the overflow.
	encoded := OverflowToJSON(overflow)
	if want := `{"fi":{"skill":{"score":"NaN"}}}`; encoded != want {
		t.Fatalf("overflow = %s, want %s", encoded, want)
	}
}

func TestSplitChecksAHolderKeySplitByNUL(t *testing.T) {
	text := `{"files_read": {"path": "` + privatePath + `"}, "other": 1}`
	attrsString, overflow := splitAttrs(func(m pcommon.Map) { m.PutStr("fi.sk\x00ill", text) })
	if got, want := attrsString["fi.sk\x00ill"], `{"other":1}`; got != want {
		t.Fatalf("fi.skill = %q, want %q", got, want)
	}
	assertNoPath(t, attrsString, overflow)
}

func TestSplitChecksAnEvalAttributesMap(t *testing.T) {
	_, overflow := splitAttrs(func(m pcommon.Map) {
		held := m.PutEmptyMap("eval_attributes")
		held.PutStr("fi.skill.files_read.path", privatePath)
		held.PutStr("normal", "kept")
	})
	if got, want := fmt.Sprint(overflow["eval_attributes"]), "map[normal:kept]"; got != want {
		t.Fatalf("eval_attributes = %s, want %s", got, want)
	}
}

func TestSplitDropsAnOrdinalNestedUnderAContainer(t *testing.T) {
	// Ordinals stay only at the top of an attribute map, under the exact key.
	text := `{"skill": {"files_read": {"ordinal": [1]}}, "other": 1}`
	attrsString, _ := splitAttrs(func(m pcommon.Map) { m.PutStr("fi", text) })
	if got, want := attrsString["fi"], `{"other":1}`; got != want {
		t.Fatalf("fi = %q, want %q", got, want)
	}
}

func TestSplitDropsHolderTextEncodedMoreThanTwice(t *testing.T) {
	// Read as the Python checks read it: two layers of JSON text at most.
	text := `{"fi.skill.files_read.path": "` + privatePath + `"}`
	for i := 0; i < 2; i++ {
		encoded, err := json.Marshal(text)
		if err != nil {
			t.Fatal(err)
		}
		text = string(encoded)
	}
	attrsString, overflow := splitAttrs(func(m pcommon.Map) { m.PutStr("eval_attributes", text) })
	if got, ok := attrsString["eval_attributes"]; ok {
		t.Fatalf("text encoded three times was kept: %q", got)
	}
	assertNoPath(t, attrsString, overflow)
}

func TestSplitChecksAnEvalAttributesMapNestedInEvalAttributesText(t *testing.T) {
	// A legacy eval_attributes map is itself an attribute map, at any depth.
	text := `{"eval_attributes": {"fi.skill.files_read.path": "` + privatePath + `", "normal": "kept"}}`
	attrsString, overflow := splitAttrs(func(m pcommon.Map) { m.PutStr("eval_attributes", text) })
	if got, want := attrsString["eval_attributes"], `{"eval_attributes":{"normal":"kept"}}`; got != want {
		t.Fatalf("eval_attributes = %q, want %q", got, want)
	}
	assertNoPath(t, attrsString, overflow)
}

func TestSplitDropsAContainerListNamingTheNamespace(t *testing.T) {
	// A list under a container key is not cleaned item by item: one that names
	// the namespace is dropped whole.
	attrsString, overflow := splitAttrs(func(m pcommon.Map) {
		items := m.PutEmptySlice("fi.skill")
		items.AppendEmpty().SetEmptyMap().PutEmptyMap("files_read").PutStr("path", privatePath)
		m.PutStr("normal", "kept")
	})
	if _, ok := overflow["fi.skill"]; ok {
		t.Fatalf("a container list naming the namespace was kept: %v", overflow["fi.skill"])
	}
	if attrsString["normal"] != "kept" {
		t.Fatalf("other attributes were not stored: %v", attrsString)
	}
	assertNoPath(t, attrsString, overflow)
}
