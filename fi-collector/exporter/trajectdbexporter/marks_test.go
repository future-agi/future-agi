package trajectdbexporter

import (
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// Every span carries both marks, spelled as the backend's writer spells them
// (test_w6_observe_scale_and_polish_live.py holds the same tag texts).
func TestEverySpanCarriesTheMarks(t *testing.T) {
	const parent = "0102030405060708"
	for _, tc := range []struct {
		name, root, mark string
		child            bool
		tags             []string
	}{
		{name: "root", root: "1", mark: "[]"},
		{name: "child", root: "0", mark: "[]", child: true},
		{name: "tags", root: "1", mark: `["prod","a,\"b\"","50%_<x>&","é\\"]`, tags: []string{"prod", `a,"b"`, "50%_<x>&", `é\`}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			traces := buildOTLPSpan()
			span := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
			span.SetParentSpanID(pcommon.SpanID{})
			if tc.child {
				span.SetParentSpanID(pcommon.SpanID{1, 2, 3, 4, 5, 6, 7, 8})
			}
			if tc.tags != nil {
				list := span.Attributes().PutEmptySlice("tag.tags")
				for _, tag := range tc.tags {
					list.AppendEmpty().SetStr(tag)
				}
			}
			rows, err := Convert(traces)
			if err != nil {
				t.Fatal(err)
			}
			stored := rows[0]["attrs_string"].(map[string]string)
			if stored[RootMark] != tc.root || stored[TagsMark] != tc.mark {
				t.Errorf("marks = %q, %q, want %q, %q", stored[RootMark], stored[TagsMark], tc.root, tc.mark)
			}
			if tc.child && rows[0]["parent_span_id"] != parent {
				t.Errorf("parent = %v", rows[0]["parent_span_id"])
			}
			// A row read back from the dead-letter file keeps them.
			RenameReserved(stored)
			if stored[RootMark] != tc.root || stored[TagsMark] != tc.mark {
				t.Errorf("a resent row lost its marks: %v", stored)
			}
		})
	}
}
