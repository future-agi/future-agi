package manifest

import (
	"os"
	"regexp"
	"slices"
	"testing"
)

// runtimeTriggerAdapter mirrors connectortriggers' ControlPlane adapterAuthorizer:
// what a gateway would offer, not merely what a record declares.
func runtimeTriggerAdapter(app string) func(TriggerEvent) bool {
	return func(e TriggerEvent) bool {
		if e.Delivery == "poll" {
			return e.Signature.Scheme == "none" && app == "gmail" && e.Event == "new_email"
		}
		return e.Delivery == "webhook" && e.Signature.Scheme == "hmac-sha256" &&
			slices.Contains([]string{"raw", "stripe-v1", "slack-v0", "twilio-sha1"}, e.Signature.Format)
	}
}

// TestRepoCatalogTriggerCoverage counts only events the runtime can verify, so
// a record it would never offer (a webhook with scheme none) cannot raise it.
func TestRepoCatalogTriggerCoverage(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	const minApps, minEvents = 67, 149
	apps, events := map[string]bool{}, 0
	schemes := map[string]int{}
	for _, app := range cat.Apps {
		if app.Lifecycle.Status != "active" {
			continue
		}
		for _, p := range app.Providers {
			if p.Triggers == nil || p.Lifecycle.Status != "active" {
				continue
			}
			offered := TriggerEvents(app, p, runtimeTriggerAdapter(app.ID))
			if len(offered) != len(p.Triggers.Events) {
				t.Errorf("%s/%s declares %d events but the runtime would offer %d", app.ID, p.ID, len(p.Triggers.Events), len(offered))
			}
			if apps[app.ID] {
				t.Errorf("%s declares triggers on more than one active provider", app.ID)
			}
			seen := map[string]bool{}
			for _, e := range offered {
				if seen[e.Event] {
					t.Errorf("%s/%s repeats event %s", app.ID, p.ID, e.Event)
				}
				seen[e.Event] = true
				cited := map[string]bool{}
				for _, s := range e.Sources {
					if cited[s.Fact] {
						t.Errorf("%s/%s %s cites %s twice", app.ID, p.ID, e.Event, s.Fact)
					}
					cited[s.Fact] = true
					if !VendorOwned(app, s.URL) {
						t.Errorf("%s/%s %s cites %s, which the vendor does not own", app.ID, p.ID, e.Event, s.URL)
					}
				}
				key := e.Delivery + " " + e.Signature.Scheme
				if e.Signature.Format != "" {
					key += " " + e.Signature.Format
				}
				if e.Signature.Encoding == "base64" {
					key += " base64"
				}
				schemes[key]++
			}
			if len(offered) > 0 {
				apps[app.ID] = true
				events += len(offered)
			}
		}
	}
	if len(apps) < minApps || events < minEvents {
		t.Errorf("runtime-eligible triggers: %d apps, %d events; want at least %d and %d", len(apps), events, minApps, minEvents)
	}
	for _, id := range []string{"github", "gmail", "jira", "linear", "notion", "sentry", "slack", "stripe", "typeform"} {
		if !apps[id] {
			t.Errorf("%s lost its triggers", id)
		}
	}
	t.Logf("%d apps, %d events, by delivery and signature: %v", len(apps), events, schemes)
}

// Vendors whose documented signing looks close to a supported format but is
// not, or whose docs leave a needed fact open. A record would be a guess.
func TestRepoCatalogLeavesNearMissTriggersUndeclared(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	for id, reason := range map[string]string{
		"openrouter":        `signs "<t>,<body>" with a comma inside a t=,v1= header`,
		"rootly":            "signs the timestamp and body with no separator inside a t=,v1= header",
		"mistral-ai":        "Standard Webhooks (id, timestamp and body)",
		"razorpay":          "the event id is only in x-razorpay-event-id and the type only in the body; headers identity needs both in headers",
		"fireflies":         "a changed transcript or summary is sent again under the same meeting id, with no event id",
		"mailerlite":        "no event id: a second unsubscribe repeats the subscriber id",
		"kit":               "up to 100 events in one delivery",
		"line":              "several events in one delivery",
		"whatsapp-business": "several messages in one delivery",
		"shortcut":          "one event can change several objects, in no documented order",
		"cal":               "the docs do not state the digest encoding",
		"gusto":             "the docs do not state the digest encoding",
		"workable":          "the docs do not state the digest encoding",
		"pendo":             "the docs do not state the digest encoding",
		"fivetran":          "the docs do not name the signature header",
		"rocketreach":       "numeric profile id and no event type",
		"adyen":             "the HMAC key is hex-decoded before use",
		"coingecko":         "signs timestamp, event id and body",
		"socket":            "base64 in an s= part",
		"intercom":          "HMAC-SHA1",
		"zendesk":           "timestamp plus body in a second header",
		"customer-io":       "v0:timestamp:body with the vendor's own timestamp header",
		"microsoft-teams":   "the HMAC is in an Authorization header with a base64-decoded key",
	} {
		app := cat.App(id)
		if app == nil {
			t.Errorf("no app %s", id)
			continue
		}
		for _, p := range app.Providers {
			if p.Triggers != nil {
				t.Errorf("%s/%s declares triggers: %s", id, p.ID, reason)
			}
		}
	}
}

// Identity is one id and one type per delivery, so a pointer into a list reads
// one element and the rest of a batch is never matched. Only a vendor that
// documents exactly one element may use one.
func TestRepoCatalogTriggerIdentityIsNotAListElement(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	index := regexp.MustCompile(`/[0-9]+(/|$)`)
	single := map[string]string{"attio": "Currently, each delivery contains exactly one event"}
	for _, app := range cat.Apps {
		for _, p := range app.Providers {
			if p.Triggers == nil || single[app.ID] != "" {
				continue
			}
			for _, e := range p.Triggers.Events {
				if index.MatchString(e.Payload.EventIDPointer) || index.MatchString(e.Payload.EventTypePointer) {
					t.Errorf("%s/%s %s reads its identity from a list element", app.ID, p.ID, e.Event)
				}
			}
		}
	}
}
