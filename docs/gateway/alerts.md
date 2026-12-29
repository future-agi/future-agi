# Email alerts over SMTP

Email alerts are sent through the SMTP server configured for the alert
channel (`host`, `port`, `username`, `password`, `from_email`, `use_tls`).

## use_tls

`use_tls` defaults to on. The gateway connects, upgrades the connection with
STARTTLS, and only then logs in and sends the mail.

**Warning: with `use_tls` off, the SMTP username and password are sent in
plaintext, and so is the alert mail itself.** Nothing encrypts the
connection, so anyone on the network path can read the credentials. Turn
`use_tls` off only for a trusted local relay.

## Certificates and SSL_CERT_FILE

With `use_tls` on, the STARTTLS certificate is verified against the default
trust store. If your SMTP server uses a certificate from a private CA, set
`SSL_CERT_FILE` (or `SSL_CERT_DIR`) in the environment of the service that
sends alerts to a bundle that contains that CA. Python reads these
variables when it builds the default trust store. Without it, the send
fails, and the alert and **Send test** say that the certificate could not be
verified.

An alert that was made in a version before this check still sends its mail when the
certificate cannot be verified. A notice above **Email alerts** and in the alert's form
says so then. Give the mail server a certificate that can be verified, or set
`SSL_CERT_FILE`, and use **Send test**: the notice goes away. The certificate is
required once the host, the port, the username, the password or TLS of the alert
changes. Any other edit leaves the alert as it is.

When the mail server has the whole email and does not confirm it within 15 seconds, the
email is not sent again, which could bring it twice. The alert and **Send test** say that
it is not confirmed yet: look whether it arrived.

## Microsoft Teams alert channels

Gateway alert rules can deliver to a Microsoft Teams channel through a Teams
Workflow webhook. The channel uses the same delivery path as Webhook and Slack
channels and sends an Adaptive Card with the alert name, metric and value,
condition and threshold, window, firing time, and gateway or service name.

### Create a Teams Workflow webhook

1. Open the Teams channel that should receive gateway alerts.
2. Add a Workflow that uses **Post to a channel when a webhook request is
   received**. Choose the target team and channel, then save the workflow.
3. Copy the workflow's webhook URL. Keep this URL private because it grants
   access to the workflow.

### Add the channel to Gateway

In **Gateway → Alerting → Add channel**, choose **Microsoft Teams**, enter a
name, and paste the workflow URL. The URL must use `https`. Attach the channel
to an alert rule in the same way as a Webhook or Slack channel.

The equivalent gateway configuration is:

```yaml
alerting:
  channels:
    - name: operations-teams
      type: teams
      url: https://example.webhook.office.com/...
```

Teams workflow URLs are not restricted to one Microsoft host. Gateway requires
HTTPS and applies its outbound network checks when it sends an alert. Internal
or otherwise disallowed addresses are refused. Redirects are not followed.

A successful Teams Workflow delivery can return any `2xx` status, including
`202 Accepted`. Other responses and network failures are recorded as delivery
failures and are handled like failures for the other alert channels. The URL is
masked after it is saved and is not included in delivery logs.
