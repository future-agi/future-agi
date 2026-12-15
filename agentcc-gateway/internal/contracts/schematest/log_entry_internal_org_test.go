package schematest

import (
	"strings"
	"testing"
)

// FA cannot resolve the internal-service sentinel as an API key, so these
// entries need the validated request's org in metadata even without content.
func TestLogEntryV2InternalServiceOrgContract(t *testing.T) {
	const exampleFile = "log-entry-v2.json"
	const schemaFile = "log-entry-v2.schema.json"

	t.Run("example_validates", func(t *testing.T) {
		if errs := Validate(t, schemaFile, ReadExample(t, exampleFile)); len(errs) != 0 {
			t.Fatalf("log-entry v2 example fails its schema: %v", errs)
		}
	})

	t.Run("internal_service_example_names_org", func(t *testing.T) {
		example := ReadExample(t, exampleFile)
		if got := example["auth_key_id"]; got != "internal-service" {
			t.Errorf("auth_key_id = %v, want internal-service", got)
		}
		if got := example["request_origin"]; got != "fa_internal_service" {
			t.Errorf("request_origin = %v, want fa_internal_service", got)
		}
		metadata, ok := example["metadata"].(map[string]any)
		if !ok {
			t.Fatal("internal-service example must carry metadata")
		}
		org, ok := metadata["org_id"].(string)
		if !ok || strings.TrimSpace(org) == "" {
			t.Errorf("internal-service example metadata.org_id = %#v, want a nonempty string", metadata["org_id"])
		}
	})

	t.Run("schema_types_and_documents_org", func(t *testing.T) {
		schema := ReadExample(t, schemaFile)
		properties, _ := schema["properties"].(map[string]any)
		metadata, _ := properties["metadata"].(map[string]any)
		metadataProperties, _ := metadata["properties"].(map[string]any)
		org, ok := metadataProperties["org_id"].(map[string]any)
		if !ok {
			t.Fatal("schema must explicitly define metadata.org_id, not just allow arbitrary metadata strings")
		}
		if org["type"] != "string" {
			t.Errorf("metadata.org_id type = %v, want string", org["type"])
		}
		description, _ := org["description"].(string)
		description = strings.ToLower(description)
		if !strings.Contains(description, "org") || !strings.Contains(description, "request") ||
			!strings.Contains(description, "internal-service") ||
			!(strings.Contains(description, "every") || strings.Contains(description, "always") || strings.Contains(description, "required")) {
			t.Errorf("metadata.org_id description must identify the request's org and require it on every internal-service entry: %q", description)
		}
	})

	t.Run("schema_rejects_nonstring_org", func(t *testing.T) {
		for _, value := range []any{nil, float64(42), true, []any{"org-one"}, map[string]any{"id": "org-one"}} {
			example := ReadExample(t, exampleFile)
			example["metadata"].(map[string]any)["org_id"] = value
			if errs := Validate(t, schemaFile, example); len(errs) == 0 {
				t.Errorf("schema accepted metadata.org_id = %#v, want a string", value)
			}
		}
	})

	t.Run("ordinary_entries_do_not_require_org", func(t *testing.T) {
		example := ReadExample(t, exampleFile)
		delete(example, "request_origin")
		example["auth_key_id"] = "key-one"
		delete(example["metadata"].(map[string]any), "org_id")
		if errs := Validate(t, schemaFile, example); len(errs) != 0 {
			t.Errorf("ordinary entry without metadata.org_id must remain valid: %v", errs)
		}
		delete(example, "metadata")
		if errs := Validate(t, schemaFile, example); len(errs) != 0 {
			t.Errorf("ordinary entry without metadata must remain valid: %v", errs)
		}
	})
}
