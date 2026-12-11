package clickhouse25exporter

import (
	"encoding/json"
	"os"
	"reflect"
	"strings"
	"testing"

	"go.opentelemetry.io/collector/pdata/ptrace"
)

func TestSkillReadRows(t *testing.T) {
	data, err := os.ReadFile("testdata/skill_reads.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Name, Status, Skill, Tool string
		Verified                  bool
		Attributes                map[string]any
	}
	if err := json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	td := ptrace.NewTraces()
	spans := td.ResourceSpans().AppendEmpty().ScopeSpans().AppendEmpty().Spans()
	for _, c := range cases {
		span := spans.AppendEmpty()
		span.SetName(c.Name)
		switch c.Status {
		case "OK":
			span.Status().SetCode(ptrace.StatusCodeOk)
		case "ERROR":
			span.Status().SetCode(ptrace.StatusCodeError)
		case "UNSET":
		default:
			t.Fatalf("unknown fixture status %q", c.Status)
		}
		if err := span.Attributes().FromRaw(c.Attributes); err != nil {
			t.Fatal(err)
		}
	}
	rows, err := Convert(td)
	if err != nil || len(rows) != len(cases) {
		t.Fatalf("rows=%d, err=%v", len(rows), err)
	}
	const prefix = "fi.external.skill_read."
	// The one catalogue identity a verified-load filter would accept (filters.py
	// with_verified_loads): skill id, version id and digest must all match.
	catalogue := [3]string{
		"22222222-2222-4222-8222-222222222222",
		"11111111-1111-4111-8111-111111111111",
		strings.Repeat("9", 64),
	}
	for i, row := range rows {
		c := cases[i]
		attrs := row["attrs_string"].(map[string]string)
		got, want := map[string]string{}, map[string]string{}
		for k, v := range attrs {
			if strings.HasPrefix(k, prefix) {
				got[k] = v
			}
		}
		if c.Skill != "" {
			want[prefix+"evidence"] = "agent_read_unverified"
			want[prefix+"name"] = c.Skill
			want[prefix+"tool"] = c.Tool
		}
		identity := [3]string{attrs["fi.skill.id"], attrs["fi.skill.version_id"], attrs["fi.skill.digest"]}
		verified := row["name"] == "skill.load" && identity == catalogue
		if row["name"] != c.Name || verified != c.Verified || !reflect.DeepEqual(got, want) {
			t.Errorf("%s: name=%v verified=%t marker=%v want %v", c.Name, row["name"], verified, got, want)
		}
		for _, col := range []string{"attrs_number", "attrs_bool", "attributes_extra"} {
			for _, k := range reflect.ValueOf(row[col]).MapKeys() {
				if strings.HasPrefix(k.String(), prefix) {
					t.Errorf("%s: unexpected %v in %s", c.Name, k, col)
				}
			}
		}
	}
}
