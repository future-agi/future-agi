package restmcp

import "testing"

// TestBodySchemaGateRefusesDuplicateKeysInEveryGatedConnector: a name given
// twice is refused in ActiveCampaign's contact, in an argument at the top,
// and when one spelling is escaped, before anything is sent.
func TestBodySchemaGateRefusesDuplicateKeysInEveryGatedConnector(t *testing.T) {
	for _, c := range []struct {
		name, app, tool, args, pointer string
	}{
		{"ActiveCampaign email twice in contact", "activecampaign", "create_contact",
			`{"body":{"contact":{"email":"ann@example.test","firstName":"Ann","email":"marker-hidden-6e1f@example.test"}}}`, "/body/contact"},
		{"Mailgun domain_name twice", "mailgun", "send_message",
			`{"domain_name":"mg.example.test","body":{"from":"desk@mg.example.test","to":["ann@example.test"],"subject":"Hi","text":"Hi"},` +
				`"domain_name":"marker-hidden-6e1f.example.test"}`, ""},
		{"Mailjet Email twice, one spelling escaped", "mailjet", "send_email",
			`{"body":{"Messages":[{"From":{"Email":"desk@example.test"},"To":[{"Email":"ann@example.test","\u0045mail":"marker-hidden-6e1f@example.test"}],` +
				`"Subject":"Hi","TextPart":"Hi"}]}}`, "/body/Messages/0/To/0"},
		{"Shopify variable twice, one spelling escaped", "shopify", shopMutateTl,
			`{"body":{"query":"mutation($id: ID!) { tagsAdd(id: $id, tags: [\"vip\"]) { userErrors { message } } }",` +
				`"variables":{"id":"gid://shopify/Customer/1","\u0069d":"marker-hidden-6e1f"}}}`, "/body/variables"},
	} {
		t.Run(c.name, func(t *testing.T) {
			r, reqs := gateCall(t, c.app, c.tool, c.args)
			assertGateRefused(t, r, reqs, c.tool, "duplicateKey", c.pointer, "marker-hidden-6e1f")
		})
	}
}
