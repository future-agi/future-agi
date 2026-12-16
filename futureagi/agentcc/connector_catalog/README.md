# Connector catalog bundle (Django copy)

`catalog.json.gz` is the connector catalog bundle (schema `connector-catalog-bundle/v1`), gzip-compressed, for the Django app to read. `agentcc/services/connector_catalog.py` reads an uncompressed `catalog.json` here when one exists, and this `.gz` file otherwise.

It is generated. Do not edit it. To regenerate it with the gateway's copy, run this from `agentcc-gateway/`:

```
go run ./cmd/agentcc-catalog build
```

`go run ./cmd/agentcc-catalog check` fails when this copy differs from the bundle, or when any file other than this README and `catalog.json` is in this directory.

The bundle's format, and how to recompute its `sha256` from the file alone, are in `agentcc-gateway/catalog/connectors/dist/README.md`.
