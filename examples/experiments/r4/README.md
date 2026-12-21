# Experiments examples

| Folder           | What                                                                                                                                       |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `endpoint-http/` | Endpoint · a stdlib HTTP server that answers the drawer's body template, echoes each try's `traceparent` and can verify request signatures |

The generated runner scripts that used to live here, and the stand-ins their dry runs used, were removed: they
called commands and routes that do not exist.

Run the dry-run commands documented in `endpoint-http/README.md` (`python3 -I server.py --dry-run` and `python3 -I server.py --dry-run --verify-hmac s3cret` from `examples/experiments/r4/endpoint-http/`) to verify one reply per sample row, row ids in order, and HMAC verification using stdlib Python 3 only.
