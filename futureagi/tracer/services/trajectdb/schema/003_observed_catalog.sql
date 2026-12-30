-- TrajectDB-safe replacement for the ClickHouse property/observed catalog.
CREATE TABLE IF NOT EXISTS fi_observed_attribute_keys (
    organization_id String, workspace_id String, project_id String,
    source_kind String DEFAULT 'custom_attribute', attribute_key String,
    attribute_type String DEFAULT 'string', key_folded String DEFAULT '',
    first_seen DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
    last_seen DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC')
) ENGINE = MergeTree() ORDER BY (organization_id, workspace_id, project_id, source_kind, attribute_key, attribute_type);

CREATE TABLE IF NOT EXISTS fi_observed_attribute_values (
    organization_id String, workspace_id String, project_id String,
    source_kind String DEFAULT 'custom_attribute', attribute_key String,
    attribute_type String DEFAULT 'string', value_fingerprint String,
    value_json String DEFAULT '', value_search_text_folded String DEFAULT '',
    first_seen DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
    last_seen DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC')
) ENGINE = MergeTree() ORDER BY (organization_id, workspace_id, project_id, source_kind, attribute_key, attribute_type, value_fingerprint, value_json);

