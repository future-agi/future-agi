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

An alert that was last saved in a version before this check still sends its mail
when the certificate cannot be verified. Its line under **Email alerts** says so
then. Give the mail server a certificate that can be verified, or set
`SSL_CERT_FILE`, and save the alert again: from then on it is checked.
