package connectors

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
)

// Mailjet's send_email asks before it sends, and the approval card shows the
// fields of one message: From, To, Cc, Bcc, ReplyTo, Subject, TextPart and
// HTMLPart, and SandboxMode. Its body schema admits exactly that: one message
// per call, and no other field at any level, so an approved call cannot carry
// a second message, a template, an attachment or a header the card did not
// show.

// mailjetSendSchema is send_email's inputSchema body in the embedded bundle.
func mailjetSendSchema(t *testing.T) map[string]any {
	t.Helper()
	cat, err := Embedded()
	if err != nil {
		t.Fatal(err)
	}
	app := cat.Records.App("mailjet")
	if app == nil || app.Provider("futureagi-rest") == nil {
		t.Fatal("the embedded catalog has no mailjet/futureagi-rest")
	}
	for _, tool := range app.Provider("futureagi-rest").AllTools() {
		if tool.Name == "send_email" {
			return bodySchema(t, tool.InputSchema)
		}
	}
	t.Fatal("mailjet/futureagi-rest has no send_email tool")
	return nil
}

// mailjetSendSchemaOnDisk is the same schema in the generated tools file the
// bundle is built from.
func mailjetSendSchemaOnDisk(t *testing.T) map[string]any {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("apps", "mailjet", "providers", "futureagi-rest", "tools.generated.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Tools []struct {
			Name        string          `json:"name"`
			InputSchema json.RawMessage `json:"inputSchema"`
		} `json:"tools"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	for _, tool := range doc.Tools {
		if tool.Name == "send_email" {
			return bodySchema(t, tool.InputSchema)
		}
	}
	t.Fatal("tools.generated.json has no send_email tool")
	return nil
}

func bodySchema(t *testing.T, input json.RawMessage) map[string]any {
	t.Helper()
	var root map[string]any
	if err := json.Unmarshal(input, &root); err != nil {
		t.Fatal(err)
	}
	props, _ := root["properties"].(map[string]any)
	body, ok := props["body"].(map[string]any)
	if !ok {
		t.Fatalf("send_email has no body input: %s", input)
	}
	return body
}

// checkSchema is a small JSON Schema check for the keywords the send body
// uses: type, properties, required, additionalProperties false, items and
// maxItems. A keyword that changes what a value may hold and that it does not
// read is an error, so the check never passes a value by ignoring one.
func checkSchema(schema map[string]any, v any, at string) error {
	for _, k := range []string{"$ref", "allOf", "anyOf", "oneOf", "not", "if", "patternProperties", "additionalItems", "prefixItems", "unevaluatedProperties"} {
		if _, ok := schema[k]; ok {
			return fmt.Errorf("%s: the schema uses %s, which this check does not read", at, k)
		}
	}
	if typ, ok := schema["type"].(string); ok && !jsonTypeIs(v, typ) {
		return fmt.Errorf("%s: want %s", at, typ)
	}
	if obj, ok := v.(map[string]any); ok {
		props, _ := schema["properties"].(map[string]any)
		required, _ := schema["required"].([]any)
		for _, r := range required {
			if _, ok := obj[r.(string)]; !ok {
				return fmt.Errorf("%s: %s is required", at, r)
			}
		}
		if extra, ok := schema["additionalProperties"]; ok && extra != false {
			return fmt.Errorf("%s: additionalProperties is %v, which this check does not read", at, extra)
		}
		closed := schema["additionalProperties"] == false
		names := make([]string, 0, len(obj))
		for name := range obj {
			names = append(names, name)
		}
		sort.Strings(names)
		for _, name := range names {
			sub, ok := props[name].(map[string]any)
			if !ok {
				if closed {
					return fmt.Errorf("%s: %s is not allowed", at, name)
				}
				continue
			}
			if err := checkSchema(sub, obj[name], at+"."+name); err != nil {
				return err
			}
		}
	}
	if list, ok := v.([]any); ok {
		if most, ok := schema["maxItems"].(float64); ok && float64(len(list)) > most {
			return fmt.Errorf("%s: %d items, at most %v allowed", at, len(list), most)
		}
		if items, ok := schema["items"].(map[string]any); ok {
			for i, item := range list {
				if err := checkSchema(items, item, fmt.Sprintf("%s[%d]", at, i)); err != nil {
					return err
				}
			}
		}
	}
	return nil
}

func jsonTypeIs(v any, typ string) bool {
	switch typ {
	case "object":
		_, ok := v.(map[string]any)
		return ok
	case "array":
		_, ok := v.([]any)
		return ok
	case "string":
		_, ok := v.(string)
		return ok
	case "boolean":
		_, ok := v.(bool)
		return ok
	case "integer":
		f, ok := v.(float64)
		return ok && f == float64(int64(f))
	case "number":
		_, ok := v.(float64)
		return ok
	}
	return false
}

const mailjetMessage = `{
	"From": {"Email": "sender@example.test", "Name": "Sender"},
	"To": [{"Email": "to@example.test", "Name": "To"}],
	"Cc": [{"Email": "cc@example.test"}],
	"Bcc": [{"Email": "bcc@example.test"}],
	"ReplyTo": {"Email": "reply@example.test"},
	"Subject": "Hello",
	"TextPart": "Hello there",
	"HTMLPart": "<p>Hello there</p>"
}`

// mailjetBody is a send body with the given messages, and extra members at
// the body level when given.
func mailjetBody(t *testing.T, extra string, messages ...string) any {
	t.Helper()
	doc := `{"SandboxMode": true, ` + extra + `"Messages": [` + strings.Join(messages, ",") + `]}`
	var v any
	if err := json.Unmarshal([]byte(doc), &v); err != nil {
		t.Fatalf("%v in %s", err, doc)
	}
	return v
}

// withMember is mailjetMessage with one more member.
func withMember(member string) string {
	return strings.TrimSuffix(strings.TrimSpace(mailjetMessage), "}") + ", " + member + "}"
}

func checkMailjetSendBody(t *testing.T, body map[string]any) {
	t.Helper()
	if err := checkSchema(body, mailjetBody(t, "", mailjetMessage), "body"); err != nil {
		t.Fatalf("one message with every field the approval card shows is refused: %v", err)
	}
	refused := []struct {
		name string
		body any
	}{
		{"a second message", mailjetBody(t, "", mailjetMessage, mailjetMessage)},
		{"an unknown member of the body", mailjetBody(t, `"Globals": {"Subject": "x"}, `, mailjetMessage)},
		{"an unknown member of the message", mailjetBody(t, "", withMember(`"Unlisted": "x"`))},
		{"an unknown member of From", mailjetBody(t, "", strings.Replace(mailjetMessage, `"Name": "Sender"`, `"Name": "Sender", "Vars": {}`, 1))},
		{"Sender", mailjetBody(t, "", withMember(`"Sender": {"Email": "s@example.test"}`))},
		{"an unknown member of a To address", mailjetBody(t, "", strings.Replace(mailjetMessage, `"Name": "To"`, `"Name": "To", "Vars": {}`, 1))},
		{"Headers", mailjetBody(t, "", withMember(`"Headers": {"X-Extra": "x"}`))},
		{"TemplateErrorReporting", mailjetBody(t, "", withMember(`"TemplateErrorReporting": {"Email": "e@example.test"}`))},
		{"TemplateID", mailjetBody(t, "", withMember(`"TemplateID": 1`))},
		{"Variables", mailjetBody(t, "", withMember(`"Variables": {"a": "b"}`))},
		{"Attachments", mailjetBody(t, "", withMember(`"Attachments": [{"Filename": "a.txt", "ContentType": "text/plain", "Base64Content": "eA=="}]`))},
		{"InlinedAttachments", mailjetBody(t, "", withMember(`"InlinedAttachments": []`))},
		{"EventPayload", mailjetBody(t, "", withMember(`"EventPayload": "x"`))},
		{"CustomCampaign", mailjetBody(t, "", withMember(`"CustomCampaign": "x"`))},
		{"URLTags", mailjetBody(t, "", withMember(`"URLTags": "x"`))},
		{"Priority", mailjetBody(t, "", withMember(`"Priority": 1`))},
		{"TrackClicks", mailjetBody(t, "", withMember(`"TrackClicks": "disabled"`))},
	}
	for _, tc := range refused {
		if err := checkSchema(body, tc.body, "body"); err == nil {
			t.Errorf("a send body with %s is accepted", tc.name)
		}
	}
}

// The shipped bundle's send_email admits one message of the fields the
// approval card shows and refuses everything else.
func TestEmbeddedMailjetSendAdmitsOnlyWhatTheApprovalShows(t *testing.T) {
	checkMailjetSendBody(t, mailjetSendSchema(t))
}

// So does the generated tools file the bundle is built from.
func TestGeneratedMailjetSendAdmitsOnlyWhatTheApprovalShows(t *testing.T) {
	checkMailjetSendBody(t, mailjetSendSchemaOnDisk(t))
}
