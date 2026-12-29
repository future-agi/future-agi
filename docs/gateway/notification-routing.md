# Routing gateway notifications by key, metadata and status

Gateway webhooks, email alerts and alert rules can each carry **filters**, so
a notification reaches only the team that owns the request. For example, each
development team gets its own Microsoft Teams channel with only its own errors.

Without filters, every event of the organization goes to every webhook and
email alert subscribed to it, and an alert rule counts every request. That is
still the default.

## The filter

A filter has three optional parts:

| Part             | Matches                                                                                              |
| ---------------- | ---------------------------------------------------------------------------------------------------- |
| `api_keys`       | The gateway key the request used, by its gateway key id (see below).                                 |
| `metadata`       | `x-agentcc-metadata` values, by key: `application`, `service`, or any other key such as `featureId`. |
| `status_classes` | How the request failed: `4xx`, `5xx` or `provider`.                                                  |

- A part that is absent or empty matches every request.
- A request must match **every** part that is set.
- Within a part, **any one** value matches.
- Matching is **exact and case-sensitive**: `Checkout` does not match
  `checkout`, and no prefix or wildcard matching is done.

```json
{
  "api_keys": ["key_8f2c41d0"],
  "metadata": { "application": ["checkout"], "featureId": ["f-42"] },
  "status_classes": ["5xx", "provider"]
}
```

### Keys

A key in `api_keys` is the key's **gateway key id** (`gateway_key_id` on the
API key, `auth_key_id` in the request log), not the platform's own row id.
It is the id the gateway has when it evaluates an alert rule, and the one the
platform reads off each request log for webhooks and email alerts, so the
same filter means the same key in all three. The console's key picker shows
key names and stores ids, so renaming a key keeps its filter, and two keys of
one name (in different workspaces) are told apart.

A key name also matches, so filters saved by name before keep working. A
name is not unique in an organization and stops matching when the key is
renamed, so pick keys from the list rather than typing names.

The `application` and `service` keys are the same metadata the request logs
filter by. Send them on each request:

```
x-agentcc-metadata: {"application": "checkout", "service": "cart", "featureId": "f-42"}
```

### Status classes

A request that did not fail has no status class.

| Class      | The request                                                                                      |
| ---------- | ------------------------------------------------------------------------------------------------ |
| `4xx`      | The gateway refused it: bad input, a key that may not use the model, a rate or budget limit.     |
| `5xx`      | The gateway failed while serving it.                                                             |
| `provider` | The provider returned an error, or answered badly or not at all. This holds whatever the status. |

A client that ends the request itself (499) is not a failure.

## Webhooks and email alerts

Set filters in **Gateway > Webhooks > Create/Edit webhook > Filters**, or in
**Gateway > Settings > Email alerts > Filters**. Through the API, send a
`filters` object with the webhook (`/agentcc/webhooks/`) or the email alert
(`/agentcc/email-alerts/`).

- `api_keys` and `metadata` apply to every event the webhook or alert
  subscribes to.
- `status_classes` narrows `error.occurred` only. A webhook filtered to `5xx`
  still gets `guardrail.triggered` and `request.completed` for the keys and
  metadata it names.

To route by team, create one webhook per team channel, each with that team's
`application` (or `service`, or keys) in its filter.

Each webhook delivery names whose request it was:

```json
{
  "event": "error.occurred",
  "request_id": "…",
  "status_code": 502,
  "api_key_id": "key_8f2…",
  "api_key_name": "checkout-prod",
  "application": "checkout",
  "service": "cart",
  "status_class": "provider",
  "error_code": "upstream_error",
  "metadata": {
    "application": "checkout",
    "service": "cart",
    "featureId": "f-42"
  }
}
```

The payload also has the request's `cost`, as in its request log. It is `null`
when no price is known for the model, and `0` only when the request cost nothing.

`metadata` holds `application`, `service` and each other metadata key the
webhook's filter names. Event emails list the key, application, service and
status class of the request that fired them.

## Alert rules

Set filters in **Gateway > Monitoring > Alerts > Create/Edit alert rule >
Filters**. The rule then counts only matching requests toward its threshold.
For example, `error_count >= 5 over 5m` with `application: checkout` and
`status_classes: 5xx` fires on five checkout 5xx errors in five minutes, and
notifies only the channels on that rule.

The org config push carries the filter on the rule:

```json
{
  "alerting": {
    "enabled": true,
    "rules": [
      {
        "name": "checkout-5xx",
        "metric": "error_count",
        "condition": ">=",
        "threshold": 5,
        "window": "5m",
        "channels": ["checkout-teams"],
        "filters": {
          "metadata": { "application": ["checkout"] },
          "status_classes": ["5xx"]
        }
      }
    ],
    "channels": [
      { "name": "checkout-teams", "type": "webhook", "url": "https://…" }
    ]
  }
}
```

A request that the gateway refuses itself counts too when it has a row in the
request log: for example an unknown model (`4xx`), a provider that the
organization's provider lock excludes, a budget or a rate limit. A request with
a key that is not valid counts for no organization.

A rule with a status-class filter counts only requests that failed with that
class, whatever its metric. The alert's webhook payload carries the rule's
`filters`, and its Slack message ends with a `Filter:` line.

Rules are checked each time a request ends. A rule that no traffic can meet,
such as `request_count < 1`, is also checked every 10 seconds, once it has
counted one whole window, unless a request is still running. Without a cooldown
(`0s`) it sends one alert per window.

On a gateway with Redis (`redis.enabled`) there is no such timer, because each
gateway counts its own requests and one of several can be idle while the others
work. There, a rule for too little traffic says nothing while traffic is
stopped. A pause of at least two windows is reported when traffic is back, as
soon as the first request after it begins. With several gateways, that alert can
mean that only the gateway that sends it was idle.

Organization alert rules run in the gateway's `alerting` plugin, which must be
loaded (`alerting.enabled` in the gateway config).
