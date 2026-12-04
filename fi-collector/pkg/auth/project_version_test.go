package auth

import (
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

func TestStampClearsProducerVersionStamp(t *testing.T) {
	a, result, key := newTypedAuth(&typedRecordingResolver{known: map[string]ResolvedProject{"p": {ID: "id-p"}}})
	attrs := stampOne(t, a, key, result, "p", func(m pcommon.Map) { m.PutStr("fi.project_version_id", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa") })
	if _, present := attrs.Get("fi.project_version_id"); present {
		t.Fatal("producer-supplied fi.project_version_id survived stamping")
	}
}
