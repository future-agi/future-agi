package normalization

import (
	"math"
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

func TestNoSession(t *testing.T) {
	nonEmptyBytes := pcommon.NewValueBytes()
	nonEmptyBytes.Bytes().FromRaw([]byte("s"))
	nonEmptySlice := pcommon.NewValueSlice()
	nonEmptySlice.Slice().AppendEmpty().SetStr("s")
	nonEmptyMap := pcommon.NewValueMap()
	nonEmptyMap.Map().PutStr("k", "v")

	cases := []struct {
		name string
		v    pcommon.Value
		want bool
	}{
		{"empty value", pcommon.NewValueEmpty(), true},
		{"empty string", pcommon.NewValueStr(""), true},
		{"int zero", pcommon.NewValueInt(0), true},
		{"double zero", pcommon.NewValueDouble(0), true},
		{"double negative zero", pcommon.NewValueDouble(math.Copysign(0, -1)), true},
		{"bool false", pcommon.NewValueBool(false), true},

		{"normal id", pcommon.NewValueStr("sess-123"), false},
		{"string zero", pcommon.NewValueStr("0"), false},
		{"string false", pcommon.NewValueStr("false"), false},
		{"whitespace string", pcommon.NewValueStr(" "), false},
		{"int non-zero", pcommon.NewValueInt(42), false},
		{"int negative", pcommon.NewValueInt(-1), false},
		{"double non-zero", pcommon.NewValueDouble(0.5), false},
		{"bool true", pcommon.NewValueBool(true), false},
		{"empty bytes", pcommon.NewValueBytes(), true},
		{"bytes", nonEmptyBytes, false},
		{"empty slice", pcommon.NewValueSlice(), true},
		{"slice", nonEmptySlice, true},
		{"empty map", pcommon.NewValueMap(), true},
		{"map", nonEmptyMap, true},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := NoSession(c.v); got != c.want {
				t.Errorf("NoSession(%s %q) = %v, want %v", c.v.Type(), c.v.AsString(), got, c.want)
			}
		})
	}
}

func TestNoSessionCountsListsAndMaps(t *testing.T) {
	m := pcommon.NewValueMap()
	m.Map().PutStr("k", "v")
	before := NonScalarSessionIDs()

	NoSession(pcommon.NewValueSlice())
	NoSession(m)
	NoSession(pcommon.NewValueStr(""))
	NoSession(pcommon.NewValueStr("sess-123"))

	if got := NonScalarSessionIDs() - before; got != 2 {
		t.Errorf("NonScalarSessionIDs grew by %d, want 2 (one list, one map)", got)
	}
}
