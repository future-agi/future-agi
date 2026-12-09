package manifest

import (
	"os"
	"reflect"
	"testing"
)

// These are vendor webhook descriptors, not a claim that an MCP credential
// provisions a webhook or that a runtime adapter is installed and authorized.
func TestRepoCatalogDeclaresVendorWebhookTriggers(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatalf("catalog/connectors is not valid:\n%v", err)
	}
	const (
		linearWebhooks  = "https://linear.app/developers/webhooks"
		sentryWebhooks  = "https://docs.sentry.io/organization/integrations/integration-platform/webhooks/"
		slackWebhooks   = "https://api.slack.com/authentication/verifying-requests-from-slack"
		slackEvents     = "https://api.slack.com/apis/events-api"
		githubEvents    = "https://docs.github.com/en/webhooks/webhook-events-and-payloads"
		githubSignature = "https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries"
		stripeEvents    = "https://docs.stripe.com/api/events/types"
		stripeObject    = "https://docs.stripe.com/api/events/object"
		stripeWebhooks  = "https://docs.stripe.com/webhooks"
	)
	for _, c := range []struct {
		app, provider   string
		previousVersion string
		header, prefix  string
		format          string
		payload         TriggerPayload
		events          map[string]string
		citations       map[string]string
	}{
		{
			app: "github", provider: "remote-pat", previousVersion: "1.1.0",
			header: "X-Hub-Signature-256", prefix: "sha256=", format: "raw",
			payload: TriggerPayload{
				EventIDPointer: "/id", EventTypePointer: "/type", IdentitySource: "github-headers",
			},
			events: map[string]string{
				"push":         "This event occurs when there is a push to a repository branch.",
				"pull_request": "This event occurs when there is activity on a pull request.",
			},
			citations: map[string]string{
				"event":                    githubEvents,
				"description":              githubEvents,
				"delivery":                 githubEvents,
				"signature.scheme":         githubSignature,
				"signature.header":         githubSignature,
				"signature.prefix":         githubSignature,
				"signature.format":         githubSignature,
				"payload.eventIdPointer":   githubEvents,
				"payload.eventTypePointer": githubEvents,
				"payload.identitySource":   githubEvents,
			},
		},
		{
			app: "linear", provider: "mcp", previousVersion: "1.0.1",
			header: "Linear-Signature", prefix: "", format: "raw",
			payload: TriggerPayload{EventIDPointer: "/id", EventTypePointer: "/type", IdentitySource: "headers", EventIDHeader: "Linear-Delivery", EventTypeHeader: "Linear-Event"},
			events: map[string]string{
				"Issue":   "Data change notifications for issues.",
				"Comment": "Data change notifications for issue comments.",
			},
			citations: map[string]string{
				"event":                    linearWebhooks,
				"description":              linearWebhooks,
				"delivery":                 linearWebhooks,
				"signature.scheme":         linearWebhooks,
				"signature.header":         linearWebhooks,
				"signature.prefix":         linearWebhooks,
				"signature.format":         linearWebhooks,
				"payload.eventIdPointer":   linearWebhooks,
				"payload.eventTypePointer": linearWebhooks,
				"payload.identitySource":   linearWebhooks,
				"payload.eventIdHeader":    linearWebhooks,
				"payload.eventTypeHeader":  linearWebhooks,
			},
		},
		{
			app: "sentry", provider: "mcp", previousVersion: "1.0.0",
			header: "Sentry-Hook-Signature", prefix: "", format: "raw",
			payload: TriggerPayload{EventIDPointer: "/id", EventTypePointer: "/type", IdentitySource: "headers", EventIDHeader: "Request-ID", EventTypeHeader: "Sentry-Hook-Resource"},
			events: map[string]string{
				"issue":       "Sentry integrations that have subscribed to issue webhooks can receive information about an issue being created and changing state.",
				"event_alert": "Sentry integrations which have been made available as alert actions can receive issue alert webhooks.",
			},
			citations: map[string]string{
				"event":                    "event-specific",
				"description":              "event-specific",
				"delivery":                 sentryWebhooks,
				"signature.scheme":         sentryWebhooks,
				"signature.header":         sentryWebhooks,
				"signature.prefix":         sentryWebhooks,
				"signature.format":         sentryWebhooks,
				"payload.eventIdPointer":   sentryWebhooks,
				"payload.eventTypePointer": sentryWebhooks,
				"payload.identitySource":   sentryWebhooks,
				"payload.eventIdHeader":    sentryWebhooks,
				"payload.eventTypeHeader":  sentryWebhooks,
			},
		},
		{
			app: "slack", provider: "mcp", previousVersion: "1.1.0",
			header: "X-Slack-Signature", prefix: "v0=", format: "slack-v0",
			payload: TriggerPayload{EventIDPointer: "/event_id", EventTypePointer: "/event/type", IdentitySource: "payload"},
			events: map[string]string{
				"app_mention":    "Subscribe to only the message events that mention your app or bot",
				"reaction_added": "A member has added an emoji reaction to an item",
			},
			citations: map[string]string{
				"event":                    "event-specific",
				"description":              "event-specific",
				"delivery":                 slackEvents,
				"signature.scheme":         slackWebhooks,
				"signature.header":         slackWebhooks,
				"signature.prefix":         slackWebhooks,
				"signature.format":         slackWebhooks,
				"payload.eventIdPointer":   slackEvents,
				"payload.eventTypePointer": slackEvents,
				"payload.identitySource":   slackEvents,
			},
		},
		{
			app: "stripe", provider: "agent-key", previousVersion: "1.0.0",
			header: "Stripe-Signature", prefix: "v1=", format: "stripe-v1",
			payload: TriggerPayload{
				EventIDPointer: "/id", EventTypePointer: "/type", IdentitySource: "payload", OccurredAtPointer: "/created",
			},
			events: map[string]string{
				"checkout.session.completed": "Occurs when a Checkout Session has been successfully completed.",
				"payment_intent.succeeded":   "Occurs when a PaymentIntent has successfully completed payment.",
			},
			citations: map[string]string{
				"event":                     stripeEvents,
				"description":               stripeEvents,
				"delivery":                  stripeWebhooks,
				"signature.scheme":          stripeWebhooks,
				"signature.header":          stripeWebhooks,
				"signature.prefix":          stripeWebhooks,
				"signature.format":          stripeWebhooks,
				"payload.eventIdPointer":    stripeObject,
				"payload.eventTypePointer":  stripeObject,
				"payload.identitySource":    stripeObject,
				"payload.occurredAtPointer": stripeObject,
			},
		},
	} {
		t.Run(c.app+"/"+c.provider, func(t *testing.T) {
			app := cat.App(c.app)
			if app == nil {
				t.Fatalf("no app %s", c.app)
			}
			p := app.Provider(c.provider)
			if p == nil || p.Triggers == nil {
				t.Fatalf("provider %s has no trigger declarations", c.provider)
			}
			if len(p.Triggers.Events) != len(c.events) {
				t.Fatalf("got %d events, want %d", len(p.Triggers.Events), len(c.events))
			}
			seen := map[string]bool{}
			for _, event := range p.Triggers.Events {
				t.Run(event.Event, func(t *testing.T) {
					description, ok := c.events[event.Event]
					if !ok || seen[event.Event] {
						t.Fatalf("unexpected or repeated event %q", event.Event)
					}
					seen[event.Event] = true
					if event.Description != description || event.Delivery != "webhook" {
						t.Errorf("description/delivery = %q/%q, want %q/webhook", event.Description, event.Delivery, description)
					}
					sig := event.Signature
					if sig.Scheme != "hmac-sha256" || sig.Header != c.header || sig.Prefix == nil || *sig.Prefix != c.prefix || sig.Format != c.format {
						t.Errorf("signature = %+v; want hmac-sha256, %s, %q, %s", sig, c.header, c.prefix, c.format)
					}
					if event.Payload != c.payload {
						t.Errorf("payload = %+v, want %+v", event.Payload, c.payload)
					}
					if len(event.FilterSchema) != 0 {
						t.Error("these descriptors must not invent a filter contract")
					}
					if len(event.Sources) != len(c.citations) {
						t.Errorf("got %d sources, want %d event-local facts", len(event.Sources), len(c.citations))
					}
					cited := map[string]bool{}
					for _, source := range event.Sources {
						url, ok := c.citations[source.Fact]
						if url == "event-specific" {
							if c.app == "slack" {
								url = "https://api.slack.com/events/" + event.Event
							} else {
								page := "issues/"
								if event.Event == "event_alert" {
									page = "issue-alerts/"
								}
								url = sentryWebhooks + page
							}
						}
						if !ok || cited[source.Fact] || source.URL != url || source.FetchedAt != "2026-11-16" || !VendorOwned(app, source.URL) {
							t.Errorf("unexpected, duplicate, stale or nonvendor citation: %+v", source)
						}
						cited[source.Fact] = true
					}
					for fact := range c.citations {
						if !cited[fact] {
							t.Errorf("missing event-local citation for %s", fact)
						}
					}
					selected := TriggerEvents(app, p, func(e TriggerEvent) bool { return e.Event == event.Event })
					if len(selected) != 1 || !reflect.DeepEqual(selected[0], event) {
						t.Errorf("authorized event not discoverable unchanged: %+v", selected)
					}
				})
			}
			for name := range c.events {
				if !seen[name] {
					t.Errorf("missing event %s", name)
				}
			}
			if got := TriggerEvents(app, p, func(TriggerEvent) bool { return true }); !reflect.DeepEqual(got, p.Triggers.Events) {
				t.Errorf("authorized discovery = %+v, want %+v", got, p.Triggers.Events)
			}
			for _, adapter := range []func(TriggerEvent) bool{nil, func(TriggerEvent) bool { return false }} {
				if got := TriggerEvents(app, p, adapter); len(got) != 0 {
					t.Errorf("unavailable or unauthorized adapter exposed events: %+v", got)
				}
			}

			before := *p
			before.Triggers = nil
			before.Version = c.previousVersion
			change, err := SemverDiff(&before, p)
			if err != nil || change.Bump != BumpMinor {
				t.Errorf("first trigger block must require a minor bump: %+v, %v", change, err)
			}
			if err := CheckVersionBump(&before, p); err != nil {
				t.Errorf("trigger addition requires a minor version bump: %v", err)
			}
		})
	}
}
