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
