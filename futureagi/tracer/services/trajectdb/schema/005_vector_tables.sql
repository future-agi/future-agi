-- Vector stores. A table that holds the vectors of a configurable embedding model
-- uses Array(Float32), and its reads compare vectors of one length only.
CREATE TABLE IF NOT EXISTS feedbacks (
    organization_id String, eval_id String, item_key String, id String, workspace_id String DEFAULT '',
    feedback_id String DEFAULT '', feedback_revision String DEFAULT '', feedback_input String DEFAULT '', item_id String DEFAULT '',
    input_type String DEFAULT 'text', vector_dim UInt16 DEFAULT 0, vector Array(Float32), metadata_json String DEFAULT '{}',
    _version Int64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (organization_id, eval_id, item_key)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE TABLE IF NOT EXISTS ground_truths (
    organization_id String, workspace_id String DEFAULT '', eval_id String, column_name String DEFAULT '', item_id String,
    id String, input_type String DEFAULT 'text', vector_dim UInt16 DEFAULT 0, vector Array(Float32), metadata_json String DEFAULT '{}',
    _version Int64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (organization_id, workspace_id, eval_id, column_name, item_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE TABLE IF NOT EXISTS syn (
    organization_id String, eval_id String, file_id String, chunk_id String, id String, item_id String DEFAULT '', source_dataset_id String DEFAULT '',
    chunk_text String DEFAULT '', vector Array(Float32), metadata_json String DEFAULT '{}', _version Int64 DEFAULT 0, is_deleted UInt8 DEFAULT 0,
    INDEX idx_syn_chunk_text chunk_text TYPE text GRANULARITY 1
) ENGINE = ReplacingMergeTree(_version) ORDER BY (organization_id, eval_id, file_id, chunk_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
-- The first version of this file fixed the size at 384, so a store that has the
-- table from then refuses the vectors of any other embedding model.
ALTER TABLE syn MODIFY COLUMN vector Array(Float32);
CREATE TABLE IF NOT EXISTS dataset_embeddings (
    organization_id String, dataset_id String, cell_id String, id String, input_type String DEFAULT 'text', vector_dim UInt16 DEFAULT 0,
    vector Array(Float32), media_url String DEFAULT '', processed_timestamp String DEFAULT '', metadata_json String DEFAULT '{}', _version Int64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (organization_id, dataset_id, cell_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE TABLE IF NOT EXISTS cluster_centroids (
    organization_id String DEFAULT '', project_id String, cluster_id String, family String DEFAULT '', centroid Nullable(Vector(384)),
    member_count UInt32 DEFAULT 0, last_updated DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'), _version Int64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (project_id, cluster_id)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE TABLE IF NOT EXISTS trace_input_embeddings (
    organization_id String DEFAULT '', project_id String, trace_id String, embedding Nullable(Vector(384)), has_issues UInt8 DEFAULT 0,
    created_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'), _version Int64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (project_id, trace_id)
TTL created_at + INTERVAL 90 DAY DELETE
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE TABLE IF NOT EXISTS error_embeddings (
    organization_id String DEFAULT '', project_id String, error_detail_pk String, id String, error_id String DEFAULT '', trace_id String DEFAULT '',
    category String DEFAULT 'Uncategorized', family String DEFAULT 'Uncategorized', clustered UInt8 DEFAULT 0, vector Nullable(Vector(384)),
    embedded_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'), metadata_json String DEFAULT '{}', _version Int64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (project_id, error_detail_pk)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE TABLE IF NOT EXISTS f6_grouping_features (
    organization_id String, project_id String, occurrence_id String, view String, source_digest String, text_digest String,
    feature_digest String, model String, model_revision Nullable(String), serving_release String, dimension UInt16 DEFAULT 0, vector Array(Float64),
    stored_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC')
) ENGINE = ReplacingMergeTree(stored_at) ORDER BY (organization_id, project_id, occurrence_id, view, source_digest, feature_digest)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE TABLE IF NOT EXISTS f6_grouping_buckets (
    organization_id String, project_id String, bucket_key String, occurrence_id String, view String, source_digest String, feature_digest String,
    stored_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC')
) ENGINE = ReplacingMergeTree(stored_at) ORDER BY (organization_id, project_id, bucket_key, occurrence_id, view, source_digest, feature_digest)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE TABLE IF NOT EXISTS all_tags_properties (
    organization_id String, metric_id String, property String, embedding Nullable(Vector(384)), metadata_json String DEFAULT '{}', _version Int64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (organization_id, metric_id, property)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE TABLE IF NOT EXISTS all_tags (
    organization_id String, metric_id String, property String, tag String, embedding Nullable(Vector(384)), _version Int64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (organization_id, metric_id, property, tag)
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
CREATE TABLE IF NOT EXISTS agentcc_semantic_cache (
    cache_scope String, model String, cache_entity_sig String, cache_key String, response_json String,
    expires_at Int64, expires_at_dt DateTime DEFAULT now(), embedding Nullable(Vector(256)), _version Int64 DEFAULT 0, is_deleted UInt8 DEFAULT 0
) ENGINE = ReplacingMergeTree(_version) ORDER BY (cache_scope, model, cache_entity_sig)
TTL expires_at_dt DELETE
SETTINGS allow_experimental_replacing_merge_with_cleanup = 1;
