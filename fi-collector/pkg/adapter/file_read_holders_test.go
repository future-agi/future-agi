package adapter

import (
	"fmt"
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
	// Cut short, so it does not read as an object; the mark's "_" is escaped.
	text := `{"fi.skill.files_read.path": "` + privatePath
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
