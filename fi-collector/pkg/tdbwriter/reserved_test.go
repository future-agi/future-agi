package tdbwriter

import (
	"encoding/json"
	"reflect"
	"testing"
)

func TestSanitizeSpanRowAllowsCustomerIDAndPrefixesReserved(t *testing.T) {
	if spanReservedName("customer_id") || spanReservedName("Customer_ID") {
		t.Fatal("customer_id must not be reserved")
	}
	reserved := []string{"project_id", "org_id", "workspace_id", "tenant_id", "id", "_version", "is_deleted"}
	for _, name := range reserved {
		if !spanReservedName(name) {
			t.Fatalf("%q must remain reserved", name)
		}
	}

	row := map[string]any{
		"project_id": "owner-project",
		"attributes": map[string]any{
			"customer_id":  "00123456",
			"project_id":   "evil",
			"org_id":       "evil",
			"workspace_id": "evil",
			"tenant_id":    "evil",
			"id":           "evil",
			"_version":     99,
			"is_deleted":   1,
		},
		"attrs_string": map[string]string{
			"customer_id":  "00123456",
			"Customer_ID":  "00123456",
			"project_id":   "evil",
			"org_id":       "evil",
			"workspace_id": "evil",
			"tenant_id":    "evil",
			"id":           "evil",
		},
		"attrs_number": map[string]float64{
			"customer_id": 123456,
			"_version":    99,
		},
		"attrs_bool": map[string]uint8{
			"customer_id": 1,
			"is_deleted":  1,
		},
		"resource_attrs": map[string]any{
			"customer_id": "00123456",
			"project_id":  "evil",
		},
		"attributes_extra": `{"customer_id":"00123456","project_id":"evil"}`,
	}

	got := sanitizeSpanRow(row)

	wantStrings := map[string]string{
		"customer_id":       "00123456",
		"Customer_ID":       "00123456",
		"attr.project_id":   "evil",
		"attr.org_id":       "evil",
		"attr.workspace_id": "evil",
		"attr.tenant_id":    "evil",
		"attr.id":           "evil",
	}
	if !reflect.DeepEqual(got["attrs_string"], wantStrings) {
		t.Fatalf("attrs_string = %#v, want %#v", got["attrs_string"], wantStrings)
	}
	if !reflect.DeepEqual(got["attrs_number"], map[string]float64{"customer_id": 123456, "attr._version": 99}) {
		t.Fatalf("attrs_number = %#v", got["attrs_number"])
	}
	if !reflect.DeepEqual(got["attrs_bool"], map[string]uint8{"customer_id": 1, "attr.is_deleted": 1}) {
		t.Fatalf("attrs_bool = %#v", got["attrs_bool"])
	}
	wantAttrs := map[string]any{
		"customer_id":       "00123456",
		"attr.project_id":   "evil",
		"attr.org_id":       "evil",
		"attr.workspace_id": "evil",
		"attr.tenant_id":    "evil",
		"attr.id":           "evil",
		"attr._version":     99,
		"attr.is_deleted":   1,
	}
	if !reflect.DeepEqual(got["attributes"], wantAttrs) {
		t.Fatalf("attributes = %#v, want %#v", got["attributes"], wantAttrs)
	}
	if !reflect.DeepEqual(got["resource_attrs"], map[string]any{"customer_id": "00123456", "attr.project_id": "evil"}) {
		t.Fatalf("resource_attrs = %#v", got["resource_attrs"])
	}
	var extra map[string]any
	if err := json.Unmarshal([]byte(got["attributes_extra"].(string)), &extra); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(extra, map[string]any{"customer_id": "00123456", "attr.project_id": "evil"}) {
		t.Fatalf("attributes_extra = %#v", extra)
	}
}
