package trajectdbexporter

import (
	"reflect"
	"testing"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// TrajectDB reads columns from the attributes first. No attribute a sender
// names after a column may reach the row under that name, in any of the maps it
// is merged from; its value is kept under `attr.<name>`.
func TestSenderAttributesCannotFillColumns(t *testing.T) {
	const evil = "99999999-9999-4999-8999-999999999999"
	put := func(m pcommon.Map) {
		for name := range reservedNames {
			m.PutStr(name, evil)
		}
		m.PutStr("Project_ID", evil)
		m.PutStr("customer_id", "00123456")
		m.PutStr("plain", "kept")
	}
	traces := buildOTLPSpan()
	rs := traces.ResourceSpans().At(0)
	span := rs.ScopeSpans().At(0).Spans().At(0)
	put(rs.Resource().Attributes())
	put(span.Attributes())
	span.Attributes().PutInt("org_id", 7)                                     // attrs_number
	span.Attributes().PutBool("is_deleted", true)                             // attrs_bool
	span.Attributes().PutEmptyMap("tenant_id").PutStr("project_id", "nested") // attributes_extra
	rows, err := Convert(traces)
	if err != nil {
		t.Fatal(err)
	}
	row := rows[0]
	for _, column := range []string{"attrs_string", "attrs_number", "attrs_bool", "attributes_extra", "resource_attrs"} {
		names := reflect.ValueOf(row[column]).MapKeys()
		for _, name := range names {
			if isMark(name.String()) && column == "attrs_string" {
				continue // the collector's own, checked below
			}
			if ReservedName(name.String()) {
				t.Errorf("%s holds the column name %q", column, name)
			}
		}
	}
	stored := row["attrs_string"].(map[string]string)
	if stored[RootMark] != "1" || stored[TagsMark] != "[]" || stored["attr."+RootMark] != evil || stored["attr."+TagsMark] != evil {
		t.Errorf("a sender replaced a mark: %v", stored)
	}
	if stored["attr.project_id"] != evil || stored["attr.Project_ID"] != evil || stored["attr.workspace_id"] != evil || stored["attr.id"] != evil || stored["attr._version"] != evil || stored["plain"] != "kept" {
		t.Errorf("attrs_string = %v, want the values under attr.<name>", stored)
	}
	if stored["customer_id"] != "00123456" {
		t.Errorf("attrs_string[customer_id] = %q, want %q", stored["customer_id"], "00123456")
	}
	if _, prefixed := stored["attr.customer_id"]; prefixed {
		t.Errorf("customer_id was unexpectedly prefixed: %v", stored)
	}
	if ReservedName("customer_id") || ReservedName("Customer_ID") {
		t.Errorf("customer_id should not be reserved")
	}
	if got := row["resource_attrs"].(map[string]any); got["customer_id"] != "00123456" {
		t.Errorf("resource_attrs[customer_id] = %v, want %q", got["customer_id"], "00123456")
	} else if _, prefixed := got["attr.customer_id"]; prefixed {
		t.Errorf("resource_attrs customer_id was unexpectedly prefixed: %v", got)
	}
	if row["attrs_number"].(map[string]float64)["attr.org_id"] != 7 || row["attrs_bool"].(map[string]uint8)["attr.is_deleted"] != 1 ||
		!reflect.DeepEqual(row["attributes_extra"].(map[string]any)["attr.tenant_id"], map[string]any{"project_id": "nested"}) ||
		row["resource_attrs"].(map[string]any)["attr.project_id"] != evil {
		t.Errorf("values were lost: %v", row)
	}
	if row["project_id"] != "11111111-1111-4111-8111-111111111111" || row["org_id"] != "22222222-2222-4222-8222-222222222222" || row["is_deleted"] != uint8(0) {
		t.Errorf("project_id, org_id, is_deleted = %v, %v, %v", row["project_id"], row["org_id"], row["is_deleted"])
	}
}

func TestRenameReservedKeepsAnExistingName(t *testing.T) {
	attrs := map[string]string{"id": "sent", "attr.id": "sent under that name"}
	RenameReserved(attrs)
	if want := map[string]string{"attr.id": "sent under that name"}; !reflect.DeepEqual(attrs, want) {
		t.Fatalf("attrs = %v, want %v", attrs, want)
	}
}

// The sender's metadata attribute stays, and `attributes` is there and empty:
// that is what makes a resent span replace the stored one.
func TestRowKeepsTheMetadataAttribute(t *testing.T) {
	traces := buildOTLPSpan()
	traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutStr("metadata", `{"plan":"pro"}`)
	rows, err := Convert(traces)
	if err != nil {
		t.Fatal(err)
	}
	if got := rows[0]["attrs_string"].(map[string]string)["metadata"]; got != `{"plan":"pro"}` {
		t.Errorf("metadata attribute = %q", got)
	}
	if _, sent := rows[0]["metadata"]; sent {
		t.Error("the row has a metadata column, which would replace the attribute")
	}
	if got, ok := rows[0]["attributes"].(map[string]any); !ok || len(got) != 0 {
		t.Errorf("attributes = %v, want an empty object", rows[0]["attributes"])
	}
}
