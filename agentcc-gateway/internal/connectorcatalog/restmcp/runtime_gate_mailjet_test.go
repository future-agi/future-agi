package restmcp

import (
	"strings"
	"testing"
)

// TestBodySchemaGateMailjetRefusesTemplateErrorReporting: a message is a
// closed object; TemplateErrorReporting (a second address that would be
// mailed, and not shown for approval) is refused at the message before
// anything is sent, naming neither the member nor its address.
func TestBodySchemaGateMailjetRefusesTemplateErrorReporting(t *testing.T) {
	msg := strings.TrimSuffix(gateMessage, "}") +
		`,"TemplateErrorReporting":{"Email":"marker-report-3b6e@example.test","Name":"Marker Report 3b6e"}}`
	r, reqs := gateCall(t, "mailjet", "send_email", `{"body":{"Messages":[`+msg+`]}}`)
	assertGateRefused(t, r, reqs, "send_email", "additionalProperties", "/body/Messages/0",
		withMarkers("TemplateErrorReporting", "marker-report-3b6e@example.test", "Marker Report 3b6e")...)
}

// TestBodySchemaGateMailjetRefusesGlobals: the body is a closed object;
// Globals (values applied to every message, recipients and headers included)
// is refused at the body before anything is sent, naming neither the member
// nor anything in it.
func TestBodySchemaGateMailjetRefusesGlobals(t *testing.T) {
	globals := `"Globals":{"Bcc":[{"Email":"marker-globals-bcc-58a1@example.test"}],"Subject":"marker-globals-subject-58a1",` +
		`"Headers":{"X-Marker-Globals-58a1":"marker-globals-header-58a1"}}`
	for name, body := range map[string]string{
		"before Messages":  `{"body":{` + globals + `,"Messages":[` + gateMessage + `]}}`,
		"after Messages":   `{"body":{"Messages":[` + gateMessage + `],` + globals + `}}`,
		"with SandboxMode": `{"body":{"SandboxMode":true,"Messages":[` + gateMessage + `],` + globals + `}}`,
	} {
		t.Run(name, func(t *testing.T) {
			r, reqs := gateCall(t, "mailjet", "send_email", body)
			assertGateRefused(t, r, reqs, "send_email", "additionalProperties", "/body",
				withMarkers("Globals", "marker-globals-bcc-58a1@example.test", "marker-globals-subject-58a1",
					"X-Marker-Globals-58a1", "marker-globals-header-58a1")...)
		})
	}
}
