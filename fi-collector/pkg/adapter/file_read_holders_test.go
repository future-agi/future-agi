package adapter

import (
	"encoding/json"
	"fmt"
	"math"
	"os"
	"path/filepath"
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

func splitAttrsWithNumbers(build func(pcommon.Map)) (map[string]string, map[string]float64, map[string]any) {
	attrs := pcommon.NewMap()
	build(attrs)
	attrsString := map[string]string{}
	attrsNumber := map[string]float64{}
	overflow := map[string]any{}
	Split(attrs, attrsString, attrsNumber, map[string]uint8{}, overflow)
	return attrsString, attrsNumber, overflow
}

func appendNestedEvidence(items pcommon.Slice, count int) {
	for i := 0; i < count; i++ {
		item := items.AppendEmpty().SetEmptyMap()
		item.PutEmptyMap("files_read").PutStr("path", privatePath)
		item.PutStr("kept", fmt.Sprintf("kept-%d", i))
	}
}

func addNestedEvidenceHolders(
	attrs pcommon.Map,
	entries int,
	firstOrdinal, unmanaged, dropped int64,
) {
	eval := attrs.PutEmptyMap("eval_attributes")
	appendNestedEvidence(eval.PutEmptyMap("fi").PutEmptySlice("skill"), entries)
	appendNestedEvidence(eval.PutEmptySlice("fi.skill"), entries)

	ordinals := eval.PutEmptySlice("fi.skill.files_read.ordinal")
	for i := 0; i < entries; i++ {
		value := int64(i)
		if i == 0 {
			value = firstOrdinal
		}
		ordinals.AppendEmpty().SetInt(value)
	}
	eval.PutInt("fi.skill.files_read.unmanaged_count", unmanaged)
	eval.PutInt("fi.skill.files_read.dropped_count", dropped)
}

func TestSplitNestedHolderScaleBoundaries(t *testing.T) {
	const prefix = "fi.skill.files_read."
	maxCount := int64(math.MaxInt32)
	cases := []struct {
		name          string
		entries       int
		ordinal       int64
		unmanaged     int64
		dropped       int64
		wantOrdinals  bool
		ordinalCount  int
		wantUnmanaged bool
		wantDropped   bool
	}{
		{"maximum entries and counts", 32, 31, maxCount, maxCount, true, 32, true, true},
		{"one past entries", 33, 32, maxCount, maxCount, false, 0, true, true},
		{"maximum ordinal", 1, 999999, maxCount, maxCount, true, 1, true, true},
		{"one past ordinal", 1, 1000000, maxCount, maxCount, false, 0, true, true},
		{"one past unmanaged count", 32, 31, maxCount + 1, maxCount, true, 32, false, true},
		{"one past dropped count", 32, 31, maxCount, maxCount + 1, true, 32, true, false},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			attrsString, attrsNumber, overflow := splitAttrsWithNumbers(func(m pcommon.Map) {
				addNestedEvidenceHolders(m, tc.entries, tc.ordinal, tc.unmanaged, tc.dropped)
				ordinals := m.PutEmptySlice(prefix + "ordinal")
				for i := 0; i < tc.entries; i++ {
					value := int64(i)
					if i == 0 {
						value = tc.ordinal
					}
					ordinals.AppendEmpty().SetInt(value)
				}
				m.PutInt(prefix+"unmanaged_count", tc.unmanaged)
				m.PutInt(prefix+"dropped_count", tc.dropped)
			})

			assertNoPath(t, attrsString, overflow)
			eval, ok := overflow["eval_attributes"].(map[string]any)
			if !ok {
				t.Fatalf("eval_attributes was not retained as a map: %#v", overflow)
			}
			assertNestedCounts := func(values map[string]any) {
				if tc.wantOrdinals {
					ordinals, ok := values[prefix+"ordinal"].([]any)
					if !ok || len(ordinals) != tc.ordinalCount {
						t.Errorf("nested ordinals = %#v, want %d integer entries", values[prefix+"ordinal"], tc.ordinalCount)
					}
				} else if _, ok := values[prefix+"ordinal"]; ok {
					t.Errorf("nested one-past ordinal was kept: %#v", values[prefix+"ordinal"])
				}
				if tc.wantUnmanaged {
					if got := values[prefix+"unmanaged_count"]; got != int64(math.MaxInt32) {
						t.Errorf("nested unmanaged_count = %#v, want %d", got, math.MaxInt32)
					}
				} else if _, ok := values[prefix+"unmanaged_count"]; ok {
					t.Errorf("nested one-past unmanaged_count was kept: %#v", values[prefix+"unmanaged_count"])
				}
				if tc.wantDropped {
					if got := values[prefix+"dropped_count"]; got != int64(math.MaxInt32) {
						t.Errorf("nested dropped_count = %#v, want %d", got, math.MaxInt32)
					}
				} else if _, ok := values[prefix+"dropped_count"]; ok {
					t.Errorf("nested one-past dropped_count was kept: %#v", values[prefix+"dropped_count"])
				}
			}
			assertNestedCounts(eval)

			if tc.wantOrdinals {
				ordinals, ok := overflow[prefix+"ordinal"].([]any)
				if !ok || len(ordinals) != tc.ordinalCount {
					t.Errorf("top-level ordinals = %#v, want %d integer entries", overflow[prefix+"ordinal"], tc.ordinalCount)
				}
			} else if _, ok := overflow[prefix+"ordinal"]; ok {
				t.Errorf("top-level one-past ordinal was kept: %#v", overflow[prefix+"ordinal"])
			}
			if tc.wantUnmanaged {
				if got := attrsNumber[prefix+"unmanaged_count"]; got != float64(math.MaxInt32) {
					t.Errorf("top-level unmanaged_count = %v, want %d", got, math.MaxInt32)
				}
			} else if _, ok := attrsNumber[prefix+"unmanaged_count"]; ok {
				t.Errorf("top-level one-past unmanaged_count was kept")
			}
			if tc.wantDropped {
				if got := attrsNumber[prefix+"dropped_count"]; got != float64(math.MaxInt32) {
					t.Errorf("top-level dropped_count = %v, want %d", got, math.MaxInt32)
				}
			} else if _, ok := attrsNumber[prefix+"dropped_count"]; ok {
				t.Errorf("top-level one-past dropped_count was kept")
			}
		})
	}
}

func scaleEncodedText(base string, layers int) string {
	text := base
	for i := 0; i < layers; i++ {
		encoded, err := json.Marshal(text)
		if err != nil {
			panic(err)
		}
		text = string(encoded)
	}
	return text
}

func scaleEscapedText(base string, layers int) string {
	text := base
	for i := 0; i < layers; i++ {
		encoded, err := json.Marshal(text)
		if err != nil {
			panic(err)
		}
		text = string(encoded[1 : len(encoded)-1])
	}
	return text
}

func TestHolderTextScaleBoundaries(t *testing.T) {
	// Each JSON layer takes one pass to resolve and the base's own escape one
	// more, so maxUnescapes-1 layers resolve in exactly maxUnescapes passes and
	// one more layer leaves an escape after the last pass.
	base := `{"kept":"\X`
	atDepth := scaleEncodedText(base, maxUnescapes-1)
	onePastDepth := scaleEncodedText(base, maxUnescapes)
	if textNamesFileRead(atDepth) {
		t.Fatal("text at the maximum escape depth was classified as namespace evidence")
	}
	if !textNamesFileRead(onePastDepth) {
		t.Fatal("text one past the maximum escape depth was not bounded")
	}

	prefix := `{"kept":"`
	suffix := `\n"}`
	atSize := prefix + strings.Repeat("x", maxEscapedLength-len(prefix)-len(suffix)) + suffix
	onePastSize := prefix + strings.Repeat("x", maxEscapedLength-len(prefix)-len(suffix)+1) + suffix
	if textNamesFileRead(atSize) {
		t.Fatal("text at the maximum escaped length was classified as namespace evidence")
	}
	if !textNamesFileRead(onePastSize) {
		t.Fatal("text one past the maximum escaped length was not bounded")
	}

	atSizeAttrs, _ := splitAttrs(func(m pcommon.Map) {
		m.PutStr("eval_attributes", atSize)
	})
	if got := atSizeAttrs["eval_attributes"]; got != atSize {
		t.Fatalf("text at the maximum escaped length was not kept as sent: %q", got)
	}
	onePastSizeAttrs, onePastSizeOverflow := splitAttrs(func(m pcommon.Map) {
		m.PutStr("eval_attributes", onePastSize)
	})
	if got := onePastSizeAttrs["eval_attributes"]; got != onePastSize {
		t.Fatalf("text over the maximum escaped length changed unexpectedly: %q", got)
	}
	if _, ok := onePastSizeOverflow["eval_attributes"]; ok {
		t.Fatal("text over the maximum escaped length reached overflow")
	}

	unreadPrefix := `{"kept":"`
	atUnread := unreadPrefix + strings.Repeat("x", maxEscapedLength-len(unreadPrefix)-1) + `\`
	onePastUnread := unreadPrefix + strings.Repeat("x", maxEscapedLength-len(unreadPrefix)) + `\`
	if textNamesFileRead(atUnread) {
		t.Fatal("unread text at the maximum escaped length was classified as evidence")
	}
	if !textNamesFileRead(onePastUnread) {
		t.Fatal("unread text over the maximum escaped length was not bounded")
	}
	atUnreadAttrs, _ := splitAttrs(func(m pcommon.Map) {
		m.PutStr("eval_attributes", atUnread)
	})
	if got := atUnreadAttrs["eval_attributes"]; got != atUnread {
		t.Fatalf("unread text at the maximum escaped length was not kept: %q", got)
	}
	onePastUnreadAttrs, onePastUnreadOverflow := splitAttrs(func(m pcommon.Map) {
		m.PutStr("eval_attributes", onePastUnread)
	})
	if _, ok := onePastUnreadAttrs["eval_attributes"]; ok {
		t.Fatal("unread text over the maximum escaped length was kept")
	}
	if _, ok := onePastUnreadOverflow["eval_attributes"]; ok {
		t.Fatal("unread text over the maximum escaped length reached overflow")
	}

	mark := `{"fi.skill.files` + `\` + `u005fread.path":"private"}`
	atMarkDepth := scaleEscapedText(mark, maxUnescapes-1)
	onePastMarkDepth := scaleEscapedText(mark, maxUnescapes)
	if !textNamesFileRead(atMarkDepth) || !textNamesFileRead(onePastMarkDepth) {
		t.Fatal("namespace evidence was not found at or beyond the escape limit")
	}
	for name, text := range map[string]string{
		"at escape limit":   atMarkDepth,
		"over escape limit": onePastMarkDepth,
	} {
		t.Run(name, func(t *testing.T) {
			attrsString, overflow := splitAttrs(func(m pcommon.Map) {
				m.PutStr("eval_attributes", text)
			})
			if _, ok := attrsString["eval_attributes"]; ok {
				t.Fatal("escaped namespace evidence was kept")
			}
			if _, ok := overflow["eval_attributes"]; ok {
				t.Fatal("escaped namespace evidence reached overflow")
			}
		})
	}
}

type scaleFixtureCase struct {
	Name           string         `json:"name"`
	Attributes     map[string]any `json:"attributes"`
	EvalAttributes map[string]any `json:"eval_attributes"`
	Span           map[string]any `json:"span"`
	Eval           map[string]any `json:"eval"`
}

type scaleFixture struct {
	Limits struct {
		MaxEntries          int `json:"max_entries"`
		MaxOrdinal          int `json:"max_ordinal"`
		MaxCount            int `json:"max_count"`
		MaxUnescapes        int `json:"max_unescapes"`
		MaxEscapedLength    int `json:"max_escaped_length"`
		ContainerTextLayers int `json:"container_text_layers"`
		HolderItemsAtLimit  int `json:"holder_items_at_limit"`
	} `json:"limits"`
	Cases []scaleFixtureCase `json:"cases"`
}

func normalizeScaleJSON(value any) any {
	switch value := value.(type) {
	case float64:
		if math.Trunc(value) == value {
			return int64(value)
		}
	case []any:
		for i := range value {
			value[i] = normalizeScaleJSON(value[i])
		}
	case map[string]any:
		for key, item := range value {
			value[key] = normalizeScaleJSON(item)
		}
	}
	return value
}

func readScaleFixture(t *testing.T) scaleFixture {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("testdata", "file_read_scale.json"))
	if err != nil {
		t.Fatal(err)
	}
	var fixture scaleFixture
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	for i := range fixture.Cases {
		fixture.Cases[i].Attributes = normalizeScaleJSON(
			fixture.Cases[i].Attributes,
		).(map[string]any)
		fixture.Cases[i].EvalAttributes = normalizeScaleJSON(
			fixture.Cases[i].EvalAttributes,
		).(map[string]any)
	}
	return fixture
}

func scaleFixtureInt(value any) (int64, bool) {
	switch value := value.(type) {
	case int64:
		return value, true
	case float64:
		return int64(value), math.Trunc(value) == value
	default:
		return 0, false
	}
}

func assertScaleJSON(t *testing.T, got, want any) {
	t.Helper()
	gotJSON, err := json.Marshal(got)
	if err != nil {
		t.Fatal(err)
	}
	wantJSON, err := json.Marshal(want)
	if err != nil {
		t.Fatal(err)
	}
	if string(gotJSON) != string(wantJSON) {
		t.Fatalf("JSON shape = %s, want %s", gotJSON, wantJSON)
	}
}

func assertScaleProjection(
	t *testing.T,
	values map[string]any,
	numbers map[string]float64,
	expected map[string]any,
) {
	t.Helper()
	const prefix = "fi.skill.files_read."

	wantOrdinals, wantOrdinal := expected["ordinal"].([]any)
	gotOrdinals, gotOrdinal := values[prefix+"ordinal"].([]any)
	if wantOrdinal != gotOrdinal {
		t.Fatalf("ordinal presence=%v, want %v; values=%#v", gotOrdinal, wantOrdinal, values)
	}
	if wantOrdinal {
		if len(gotOrdinals) != len(wantOrdinals) {
			t.Fatalf("ordinal count=%d, want %d", len(gotOrdinals), len(wantOrdinals))
		}
		for i, want := range wantOrdinals {
			got, ok := gotOrdinals[i].(int64)
			wantNumber, wantOK := scaleFixtureInt(want)
			if !ok || !wantOK || got != wantNumber {
				t.Errorf("ordinal[%d]=%#v, want %v", i, gotOrdinals[i], want)
			}
		}
	}

	for _, name := range []string{"unmanaged_count", "dropped_count"} {
		key := prefix + name
		want, wantPresent := expected[name]
		var got any
		var gotPresent bool
		if numbers != nil {
			got, gotPresent = numbers[key]
		} else {
			got, gotPresent = values[key]
		}
		if want == nil {
			if gotPresent {
				t.Errorf("%s was kept: %#v", key, got)
			}
			continue
		}
		if !wantPresent || !gotPresent {
			t.Errorf("%s presence=%v, want true", key, gotPresent)
			continue
		}
		wantCount := int64(want.(float64))
		if numbers != nil {
			if got.(float64) != float64(wantCount) {
				t.Errorf("%s=%v, want %d", key, got, wantCount)
			}
		} else if got.(int64) != wantCount {
			t.Errorf("%s=%v, want %d", key, got, wantCount)
		}
	}
}

func TestContainerHolderListScaleBoundary(t *testing.T) {
	fixture := readScaleFixture(t)
	for _, count := range []int{
		fixture.Limits.HolderItemsAtLimit,
		fixture.Limits.HolderItemsAtLimit + 1,
	} {
		t.Run(fmt.Sprintf("%d holders", count), func(t *testing.T) {
			attrsString, overflow := splitAttrs(func(m pcommon.Map) {
				items := m.PutEmptySlice("fi.skill")
				appendNestedEvidence(items, count)
				m.PutStr("kept", "yes")
			})
			if _, ok := attrsString["fi.skill"]; ok {
				t.Fatal("a holder list naming the namespace was kept")
			}
			if _, ok := overflow["fi.skill"]; ok {
				t.Fatal("a holder list naming the namespace reached overflow")
			}
			if attrsString["kept"] != "yes" {
				t.Fatalf("sibling attribute was not retained: %#v", attrsString)
			}
		})
	}
}

func TestHolderTextContainerLayersBoundary(t *testing.T) {
	fixture := readScaleFixture(t)
	base := `{"fi.skill.files_read.path":"private","kept":"yes"}`
	atLimit := scaleEncodedText(base, fixture.Limits.ContainerTextLayers-1)
	onePast := scaleEncodedText(base, fixture.Limits.ContainerTextLayers)

	atAttrs, _ := splitAttrs(func(m pcommon.Map) {
		m.PutStr("eval_attributes", atLimit)
	})
	if got, want := atAttrs["eval_attributes"], `{"kept":"yes"}`; got != want {
		t.Fatalf("holder at the text-layer limit = %q, want %q", got, want)
	}

	onePastAttrs, onePastOverflow := splitAttrs(func(m pcommon.Map) {
		m.PutStr("eval_attributes", onePast)
	})
	if _, ok := onePastAttrs["eval_attributes"]; ok {
		t.Fatal("holder text beyond the read-layer limit was kept")
	}
	if _, ok := onePastOverflow["eval_attributes"]; ok {
		t.Fatal("holder text beyond the read-layer limit reached overflow")
	}
}

func TestSharedScaleFixtureMatchesCollectorBoundaries(t *testing.T) {
	fixture := readScaleFixture(t)
	if fixture.Limits.MaxEntries != 32 || fixture.Limits.MaxOrdinal != 999999 ||
		fixture.Limits.MaxCount != math.MaxInt32 ||
		fixture.Limits.MaxUnescapes != maxUnescapes ||
		fixture.Limits.MaxEscapedLength != maxEscapedLength ||
		fixture.Limits.ContainerTextLayers != 2 || fixture.Limits.HolderItemsAtLimit != 32 {
		t.Fatalf("fixture limits do not match collector limits: %#v", fixture.Limits)
	}
	for _, tc := range fixture.Cases {
		t.Run(tc.Name, func(t *testing.T) {
			input := make(map[string]any, len(tc.Attributes)+1)
			for key, value := range tc.Attributes {
				input[key] = value
			}
			input["eval_attributes"] = tc.EvalAttributes
			attrs := pcommon.NewMap()
			if err := attrs.FromRaw(input); err != nil {
				t.Fatal(err)
			}
			attrsString := map[string]string{}
			attrsNumber := map[string]float64{}
			attrsBool := map[string]uint8{}
			overflow := map[string]any{}
			Split(attrs, attrsString, attrsNumber, attrsBool, overflow)
			assertNoPath(t, attrsString, overflow)
			assertScaleProjection(t, overflow, attrsNumber, tc.Span)

			eval, ok := overflow["eval_attributes"].(map[string]any)
			if !ok {
				t.Fatalf("eval_attributes was not retained as a map: %#v", overflow)
			}
			assertScaleProjection(t, eval, nil, tc.Eval)

			// The fixture names the bounded values by their last segment, with
			// null for one that is dropped; the stored map keeps the full keys.
			want := make(map[string]any, len(tc.Eval))
			for key, value := range tc.Eval {
				if value == nil {
					continue
				}
				switch key {
				case "ordinal", "unmanaged_count", "dropped_count":
					key = "fi.skill.files_read." + key
				}
				want[key] = value
			}
			assertScaleJSON(t, eval, want)
		})
	}
}

// nestedNameCase is a case of the fixture shared with the Python ingestion
// tests: keys named in the namespace, or container keys, under an outer key
// whose path does not lead into the namespace.
type nestedNameCase struct {
	Name       string         `json:"name"`
	Attributes map[string]any `json:"attributes"`
	Expected   map[string]any `json:"expected"`
	// Text built by the loader and added to both Attributes and Expected.
	LongText map[string]struct {
		Head  string `json:"head"`
		Unit  string `json:"unit"`
		Times int    `json:"times"`
		Tail  string `json:"tail"`
	} `json:"long_text"`
}

func readNestedNameCases(t *testing.T) []nestedNameCase {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("testdata", "file_read_nested_names.json"))
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Cases []nestedNameCase `json:"cases"`
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	if len(fixture.Cases) == 0 {
		t.Fatal("the shared fixture has no cases")
	}
	for _, tc := range fixture.Cases {
		for key, spec := range tc.LongText {
			text := spec.Head + strings.Repeat(spec.Unit, spec.Times) + spec.Tail
			if len(text) <= maxEscapedLength || !strings.Contains(text, `\`) {
				t.Fatalf("%s: long text %s is not over the escaped length limit with a backslash", tc.Name, key)
			}
			tc.Attributes[key] = text
			tc.Expected[key] = text
		}
	}
	return fixture.Cases
}

// objectsFromText reads each top-level text value that holds a JSON object
// as that object: Split stores a cleaned container as text where the Python
// writers store the object it reads as.
func objectsFromText(values map[string]any) map[string]any {
	out := make(map[string]any, len(values))
	for key, value := range values {
		if text, ok := value.(string); ok {
			var object map[string]any
			if err := json.Unmarshal([]byte(text), &object); err == nil && object != nil {
				out[key] = object
				continue
			}
		}
		out[key] = value
	}
	return out
}

// The Python ingestion tests read the same fixture and must store the same
// attributes (test_skill_files_read_nested_scale.py).
func TestSplitMatchesTheSharedNestedNameCases(t *testing.T) {
	for _, tc := range readNestedNameCases(t) {
		t.Run(tc.Name, func(t *testing.T) {
			attrs := pcommon.NewMap()
			if err := attrs.FromRaw(tc.Attributes); err != nil {
				t.Fatal(err)
			}
			attrsString := map[string]string{}
			attrsNumber := map[string]float64{}
			attrsBool := map[string]uint8{}
			overflow := map[string]any{}
			Split(attrs, attrsString, attrsNumber, attrsBool, overflow)
			assertNoPath(t, attrsString, overflow)
			if len(attrsNumber) != 0 || len(attrsBool) != 0 {
				t.Fatalf("text values were stored as numbers or booleans: %v %v", attrsNumber, attrsBool)
			}
			stored := make(map[string]any, len(attrsString)+len(overflow))
			for key, value := range attrsString {
				stored[key] = value
			}
			for key, value := range overflow {
				stored[key] = value
			}
			assertScaleJSON(t, objectsFromText(stored), objectsFromText(tc.Expected))
		})
	}
}

func TestSplitDropsEvidenceNamedUnderAnOuterKey(t *testing.T) {
	cases := []struct {
		name         string
		build        func(pcommon.Map)
		wantString   map[string]string
		wantOverflow map[string]any
	}{
		{
			name: "the exact shape, holding nothing else",
			build: func(m pcommon.Map) {
				m.PutEmptyMap("fi.skill").PutStr("fi.skill.files_read.path", privatePath)
				m.PutStr("kept", "yes")
			},
			wantString:   map[string]string{"kept": "yes"},
			wantOverflow: map[string]any{},
		},
		{
			name: "the exact shape as container text, holding nothing else",
			build: func(m pcommon.Map) {
				m.PutStr("fi", `{"fi.skill.files_read.path": "`+privatePath+`"}`)
				m.PutStr("kept", "yes")
			},
			wantString:   map[string]string{"kept": "yes"},
			wantOverflow: map[string]any{},
		},
		{
			name: "a nested name split by a NUL character",
			build: func(m pcommon.Map) {
				held := m.PutEmptyMap("fi.skill")
				held.PutStr("fi.skill.files\x00_read.path", privatePath)
				held.PutStr("load", "kept")
			},
			wantString:   map[string]string{},
			wantOverflow: map[string]any{"fi.skill": map[string]any{"load": "kept"}},
		},
		{
			name: "an item of a container list, which is dropped whole",
			build: func(m pcommon.Map) {
				item := m.PutEmptySlice("fi.skill").AppendEmpty().SetEmptyMap()
				item.PutStr("fi.skill.files_read.path", privatePath)
				item.PutStr("load", "kept")
				m.PutStr("kept", "yes")
			},
			wantString:   map[string]string{"kept": "yes"},
			wantOverflow: map[string]any{},
		},
		{
			name: "an ordinary map left with nothing else",
			build: func(m pcommon.Map) {
				deeper := m.PutEmptyMap("custom.meta").PutEmptyMap("deeper")
				deeper.PutStr("fi.skill.files_read.path", privatePath)
				m.PutStr("kept", "yes")
			},
			wantString:   map[string]string{"kept": "yes"},
			wantOverflow: map[string]any{},
		},
		{
			name: "a list item left empty stays an item",
			build: func(m pcommon.Map) {
				items := m.PutEmptySlice("custom.items")
				items.AppendEmpty().SetEmptyMap().PutStr("fi.skill.files_read.path", privatePath)
				items.AppendEmpty().SetStr("kept")
			},
			wantString:   map[string]string{},
			wantOverflow: map[string]any{"custom.items": []any{map[string]any{}, "kept"}},
		},
		{
			// Bounded values stay only at the top of the eval_attributes map.
			name: "bounded values nested under eval_attributes",
			build: func(m pcommon.Map) {
				eval := m.PutEmptyMap("eval_attributes")
				eval.PutEmptySlice("fi.skill.files_read.ordinal").AppendEmpty().SetInt(1)
				nested := eval.PutEmptyMap("custom.meta")
				nested.PutEmptySlice("fi.skill.files_read.ordinal").AppendEmpty().SetInt(2)
				nested.PutInt("fi.skill.files_read.unmanaged_count", 3)
				nested.PutStr("note", "kept")
				eval.PutEmptyMap("fi.skill").PutInt("fi.skill.files_read.dropped_count", 4)
			},
			wantString: map[string]string{},
			wantOverflow: map[string]any{"eval_attributes": map[string]any{
				"fi.skill.files_read.ordinal": []any{int64(1)},
				"custom.meta":                 map[string]any{"note": "kept"},
			}},
		},
		{
			name: "container text under an ordinary key",
			build: func(m pcommon.Map) {
				text := `{"fi.skill.files_read.path": "` + privatePath + `", "load": "kept"}`
				m.PutEmptyMap("custom.meta").PutStr("fi.skill", text)
			},
			wantString:   map[string]string{},
			wantOverflow: map[string]any{"custom.meta": map[string]any{"fi.skill": `{"load":"kept"}`}},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			attrsString, overflow := splitAttrs(tc.build)
			assertNoPath(t, attrsString, overflow)
			assertScaleJSON(t, attrsString, tc.wantString)
			assertScaleJSON(t, overflow, tc.wantOverflow)
		})
	}
}

// JSON text under an ordinary key that names the namespace is read as
// container text is and cleaned, at the top, below a map and in a list item.
// A changed value is stored in the overflow.
func TestSplitChecksJSONTextUnderAnOrdinaryKey(t *testing.T) {
	evidence := `{"fi.skill.files_read.path": "` + privatePath + `", "load": "kept"}`
	quoted, err := json.Marshal(evidence)
	if err != nil {
		t.Fatal(err)
	}
	cases := []struct {
		name         string
		build        func(pcommon.Map)
		wantString   map[string]string
		wantOverflow map[string]any
	}{
		{
			name: "the exact shape, holding nothing else",
			build: func(m pcommon.Map) {
				m.PutStr("x", `{"fi.skill.files_read.path":"`+privatePath+`"}`)
				m.PutStr("kept", "yes")
			},
			wantString:   map[string]string{"kept": "yes"},
			wantOverflow: map[string]any{},
		},
		{
			name:         "beside a kept key",
			build:        func(m pcommon.Map) { m.PutStr("custom.note", evidence) },
			wantString:   map[string]string{},
			wantOverflow: map[string]any{"custom.note": `{"load":"kept"}`},
		},
		{
			name:         "doubly encoded",
			build:        func(m pcommon.Map) { m.PutStr("custom.note", string(quoted)) },
			wantString:   map[string]string{},
			wantOverflow: map[string]any{"custom.note": `{"load":"kept"}`},
		},
		{
			name:         "between separators Python strips",
			build:        func(m pcommon.Map) { m.PutStr("custom.note", "\x1c"+evidence+"\x1f") },
			wantString:   map[string]string{},
			wantOverflow: map[string]any{"custom.note": `{"load":"kept"}`},
		},
		{
			name:         "in a list that opens with a number",
			build:        func(m pcommon.Map) { m.PutStr("custom.note", "[0, "+evidence+"]") },
			wantString:   map[string]string{},
			wantOverflow: map[string]any{"custom.note": `[0,{"load":"kept"}]`},
		},
		{
			name: "with the mark written as a JSON escape",
			build: func(m pcommon.Map) {
				m.PutStr("custom.note", `{"fi.skill.files`+`\`+`u005fread.path": "`+privatePath+`", "load": "kept"}`)
			},
			wantString:   map[string]string{},
			wantOverflow: map[string]any{"custom.note": `{"load":"kept"}`},
		},
		{
			name: "a container key in the text",
			build: func(m pcommon.Map) {
				m.PutStr("custom.note", `{"fi": {"skill": {"files_read": {"path": "`+privatePath+`"}, "load": "kept"}}}`)
			},
			wantString:   map[string]string{},
			wantOverflow: map[string]any{"custom.note": `{"fi":{"skill":{"load":"kept"}}}`},
		},
		{
			name:         "text holding a list",
			build:        func(m pcommon.Map) { m.PutStr("custom.list", `[`+evidence+`, "plain"]`) },
			wantString:   map[string]string{},
			wantOverflow: map[string]any{"custom.list": `[{"load":"kept"},"plain"]`},
		},
		{
			name: "in a list item, cleaned in place",
			build: func(m pcommon.Map) {
				items := m.PutEmptySlice("custom.items")
				items.AppendEmpty().SetStr(evidence)
				items.AppendEmpty().SetStr("plain")
			},
			wantString:   map[string]string{},
			wantOverflow: map[string]any{"custom.items": []any{`{"load":"kept"}`, "plain"}},
		},
		{
			name:         "below a map key",
			build:        func(m pcommon.Map) { m.PutEmptyMap("custom.meta").PutStr("note", evidence) },
			wantString:   map[string]string{},
			wantOverflow: map[string]any{"custom.meta": map[string]any{"note": `{"load":"kept"}`}},
		},
		{
			// The text reads as its last copy of a, which holds nothing of the
			// namespace; it is written again, so the earlier copy is not kept.
			name: "a repeated key hiding the evidence",
			build: func(m pcommon.Map) {
				m.PutStr("custom.note", `{"a": {"fi.skill.files_read.path": "`+privatePath+`"}, "a": "kept"}`)
			},
			wantString:   map[string]string{},
			wantOverflow: map[string]any{"custom.note": `{"a":"kept"}`},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			attrsString, overflow := splitAttrs(tc.build)
			assertNoPath(t, attrsString, overflow)
			assertScaleJSON(t, attrsString, tc.wantString)
			assertScaleJSON(t, overflow, tc.wantOverflow)
		})
	}
}

// Text under an ordinary key that names the namespace with its containers and
// does not read as a JSON object or list is dropped when it looks like JSON:
// cut short, quoted, or encoded more than twice. In a list it becomes null.
func TestSplitDropsTextThatOnlyLooksLikeJSON(t *testing.T) {
	evidence := `{"fi.skill.files_read.path":"` + privatePath + `"}`
	cut := evidence[:len(evidence)-2]
	for name, text := range map[string]string{
		"cut short":                       cut,
		"a list cut short":                "[" + evidence,
		"after leading whitespace":        " \n\t" + cut,
		"after a separator Python strips": "\x1c" + cut,
		"after a NUL character":           "\x00" + cut,
		"a list opening with a number":    "[0, " + cut,
		"a list opening with 1":           "[1, " + cut,
		"a list opening with a word":      "[ true, " + cut,
		"a list opening with NaN":         "[NaN, " + evidence + "]",
		"quoted prose":                    `"see fi.skill.files_read"`,
		"nested, cut short":               `{"fi": {"n": 1, "skill": {"files_read": {"path": "` + privatePath,
		"nested, as a Python repr":        `{'fi': {'skill': {'files_read': '` + privatePath + `'}}}`,
		"nested, after an escaped break":  `"\nfi: {\nskill: {files_read: ` + privatePath,
		"encoded three times":             scaleEncodedText(evidence, 2),
		"an escaped mark, cut short":      `{"fi.skill.files` + `\` + `u005fread.path": "` + privatePath,
	} {
		t.Run(name, func(t *testing.T) {
			attrsString, overflow := splitAttrs(func(m pcommon.Map) {
				m.PutStr("custom.note", text)
				items := m.PutEmptySlice("custom.items")
				items.AppendEmpty().SetStr(text)
				items.AppendEmpty().SetStr("plain")
				m.PutStr("kept", "yes")
			})
			assertNoPath(t, attrsString, overflow)
			assertScaleJSON(t, attrsString, map[string]string{"kept": "yes"})
			assertScaleJSON(t, overflow, map[string]any{"custom.items": []any{nil, "plain"}})
		})
	}
}

// Text that looks like JSON and does not read as an object or a list is kept
// as sent when its files_read sits under no container: the key is the
// sender's own. An ordinary key stays in the string map, and input.value goes
// to the overflow as any input does. The same text under a key path that leads
// into the containers is dropped.
func TestSplitKeepsUnreadTextWithAFilesReadKeyOfItsOwn(t *testing.T) {
	for name, text := range map[string]string{
		"a Python repr":            `{'files_read': ['a.py'], 'query': 'x'}`,
		"cut short":                `{"query": "x", "files_read": ["a.py", "b.p`,
		"quoted prose":             `"how many files_read so far?"`,
		"beside a skill name":      `{"skill": "pdf", "files_read": ["a.p`,
		"beside words holding fi":  `{"file": "config.fig", "skills": 2, "files_read": ["a.p`,
		"ending in one backslash":  `{"files_read": ["C:\`,
		"with escapes that change": `{"files_read": "line\nskill \u0061`,
	} {
		t.Run(name, func(t *testing.T) {
			attrsString, overflow := splitAttrs(func(m pcommon.Map) {
				m.PutStr("custom.note", text)
				m.PutStr("input.value", text)
				m.PutEmptySlice("custom.items").AppendEmpty().SetStr(text)
				m.PutStr("x.fi.skill", text)
				m.PutEmptyMap("x.fi").PutStr("skill", text)
			})
			assertScaleJSON(t, attrsString, map[string]string{"custom.note": text})
			assertScaleJSON(t, overflow, map[string]any{
				"custom.items": []any{text},
				"input.value":  text,
			})
		})
	}
}

// Prose or code that only mentions the namespace is stored as it was sent, at
// the top, below a map and in a list.
func TestSplitKeepsProseThatMentionsTheNamespace(t *testing.T) {
	for _, text := range []string{
		"files_read = []",
		"List the keys under fi.skill.files_read before you answer.",
		`see files` + `\` + `u005fread`,
		"[INFO] files_read: 3 files",
		"[note] files_read is listed",
		"[nullable] files_read",
		"[2026-12-13 05:16:00] files_read: 3 files",
		"[0x1f] files_read",
	} {
		t.Run(text, func(t *testing.T) {
			attrsString, overflow := splitAttrs(func(m pcommon.Map) {
				m.PutStr("custom.note", text)
				m.PutEmptyMap("custom.meta").PutStr("note", text)
				m.PutEmptySlice("custom.items").AppendEmpty().SetStr(text)
			})
			assertScaleJSON(t, attrsString, map[string]string{"custom.note": text})
			assertScaleJSON(t, overflow, map[string]any{
				"custom.meta":  map[string]any{"note": text},
				"custom.items": []any{text},
			})
		})
	}
}

// Text with a backslash that is too long to resolve counts as naming the
// namespace (textNamesFileRead), so under an ordinary key it is read as JSON.
// When it does not decode it is kept as sent unless it shows the mark: prose
// and JSON cut short that never name the namespace are kept, and JSON cut
// short that holds the mark is dropped. Under a holder key such text is
// dropped (TestHolderTextScaleBoundaries).
func TestSplitReadsLongEscapedTextAsNamingTheNamespace(t *testing.T) {
	prose := "note " + strings.Repeat("x", maxEscapedLength) + `\n`
	cut := `{"kept":"` + strings.Repeat("x", maxEscapedLength) + `\n`
	marked := `{"fi.skill.files_read.path":"` + strings.Repeat("x", maxEscapedLength) + `\n`
	attrsString, overflow := splitAttrs(func(m pcommon.Map) {
		m.PutStr("custom.prose", prose)
		m.PutStr("custom.cut", cut)
		m.PutStr("custom.marked", marked)
	})
	if got := attrsString["custom.prose"]; got != prose {
		t.Fatal("long prose with a backslash was not kept as sent")
	}
	if got := attrsString["custom.cut"]; got != cut {
		t.Fatal("long JSON cut short without the namespace was not kept as sent")
	}
	if _, ok := attrsString["custom.marked"]; ok {
		t.Fatal("long JSON cut short that names the namespace was kept")
	}
	if _, ok := overflow["custom.marked"]; ok {
		t.Fatal("long JSON cut short that names the namespace reached overflow")
	}
}

// Split's cheap check finds every value the walk can change: text that names
// the namespace, a container key, and a key on any level whose name holds
// the mark, so a key path into the namespace is found however it is split
// into nested keys. A value that holds none of these is not walked.
func TestNamesNestedFileReadFindsTextAndSplitKeyPaths(t *testing.T) {
	value := func(build func(pcommon.Value)) pcommon.Value {
		v := pcommon.NewValueEmpty()
		build(v)
		return v
	}
	found := map[string]pcommon.Value{
		"text naming the namespace": value(func(v pcommon.Value) {
			v.SetStr(`{"fi.skill.files_read.path":"x"}`)
		}),
		"text with an escaped mark": value(func(v pcommon.Value) {
			v.SetStr(`files` + `\` + `u005fread`)
		}),
		"text in a list": value(func(v pcommon.Value) {
			v.SetEmptySlice().AppendEmpty().SetStr("files_read")
		}),
		"text below a map": value(func(v pcommon.Value) {
			v.SetEmptyMap().PutStr("note", "files_read")
		}),
		"a key path split at the mark": value(func(v pcommon.Value) {
			v.SetEmptyMap().PutEmptyMap("skill").PutEmptyMap("files_read").PutStr("path", "x")
		}),
		"a key split by a NUL character": value(func(v pcommon.Value) {
			v.SetEmptyMap().PutStr("files\x00_read", "x")
		}),
		"a container key": value(func(v pcommon.Value) {
			v.SetEmptyMap().PutStr("fi", "x")
		}),
	}
	for name, v := range found {
		if !namesNestedFileRead(v) {
			t.Errorf("%s was not found", name)
		}
	}
	notFound := map[string]pcommon.Value{
		"text without the mark": value(func(v pcommon.Value) {
			v.SetStr(`{"note": "kept"}`)
		}),
		"a map of plain values": value(func(v pcommon.Value) {
			m := v.SetEmptyMap()
			m.PutStr("note", "kept")
			m.PutEmptySlice("items").AppendEmpty().SetStr("kept")
		}),
		"a number": value(func(v pcommon.Value) { v.SetInt(1) }),
	}
	for name, v := range notFound {
		if namesNestedFileRead(v) {
			t.Errorf("%s was found", name)
		}
	}
}

// A key that holds the namespace after another prefix, as whole segments, is
// in it; a key that only holds the letters is not.
func TestIsFileReadKeyMatchesTheNamespaceAfterAPrefix(t *testing.T) {
	for _, key := range []string{
		"x.fi.skill.files_read.path",
		"x.fi.skill.files_read",
		"a.b.fi.skill.files_read.ordinal",
		"x.fi.skill.files\x00_read.path",
		"x.fi.skill.files_read\x00",
		"x.\x00fi.skill.files_read",
	} {
		if !IsFileReadKey(key) {
			t.Errorf("IsFileReadKey(%q) = false, want true", key)
		}
	}
	for _, key := range []string{
		"x.fi.skill.files_reader",
		"x.fi.skill.files_reader.path",
		"x.fi.skill.files_read_count",
		"fi.x.skill.files_read",
		"xfi.skill.files_read.path",
		"x.fi.skills.files_read.path",
		"other.files_read.path",
		"files_read",
	} {
		if IsFileReadKey(key) {
			t.Errorf("IsFileReadKey(%q) = true, want false", key)
		}
	}
}

// Split drops a key that holds the namespace after a prefix, whether it is
// one flat key or split into nested keys; the near misses keep their values.
func TestSplitDropsTheNamespaceAfterAPrefix(t *testing.T) {
	attrsString, overflow := splitAttrs(func(m pcommon.Map) {
		m.PutStr("x.fi.skill.files_read.path", privatePath)
		m.PutEmptySlice("x.fi.skill.files_read.ordinal").AppendEmpty().SetInt(1)
		m.PutEmptyMap("x.fi.skill.files_read").PutStr("path", privatePath)
		m.PutEmptyMap("x.fi").PutEmptyMap("skill").PutEmptyMap("files_read").PutStr("path", privatePath)
		m.PutEmptyMap("custom.meta").PutStr("y.fi.skill.files_read.path", privatePath)
		m.PutStr("x.fi.skill.files_reader", "kept-1")
		m.PutEmptyMap("fi.x").PutEmptyMap("skill").PutStr("files_read", "kept-2")
	})
	assertNoPath(t, attrsString, overflow)
	assertScaleJSON(t, attrsString, map[string]string{"x.fi.skill.files_reader": "kept-1"})
	assertScaleJSON(t, overflow, map[string]any{
		"fi.x": map[string]any{"skill": map[string]any{"files_read": "kept-2"}},
	})
}

func TestSplitKeepsAnOrdinaryValueWithoutNestedNamesAsSent(t *testing.T) {
	// Keys outside the namespace, and a container holding nothing of it,
	// leave an ordinary value as it was sent.
	attrsString, overflow := splitAttrs(func(m pcommon.Map) {
		meta := m.PutEmptyMap("custom.meta")
		meta.PutEmptyMap("files_read").PutStr("path", "kept-1")
		meta.PutStr("other.files_read.path", "kept-2")
		meta.PutStr("fi.skill.files_reader", "kept-3")
		meta.PutEmptyMap("fi").PutStr("load", "kept-4")
		m.PutEmptySlice("custom.items").AppendEmpty().SetEmptyMap().PutStr("files_read", "kept-5")
	})
	assertScaleJSON(t, attrsString, map[string]string{})
	assertScaleJSON(t, overflow, map[string]any{
		"custom.meta": map[string]any{
			"files_read":            map[string]any{"path": "kept-1"},
			"other.files_read.path": "kept-2",
			"fi.skill.files_reader": "kept-3",
			"fi":                    map[string]any{"load": "kept-4"},
		},
		"custom.items": []any{map[string]any{"files_read": "kept-5"}},
	})
}
