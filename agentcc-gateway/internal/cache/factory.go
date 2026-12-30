package cache

import (
	"fmt"
	"log/slog"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// NewBackend creates a cache Backend from config.
// Returns a MemoryBackend wrapping a new Store if backend is "memory" or unset.
func NewBackend(cfg config.CacheConfig) (Backend, error) {
	switch cfg.Backend {
	case "", "memory":
		maxBytes := storeLimit("cache.max_size_bytes", cfg.MaxSizeBytes)
		store := NewStoreWithMaxBytes(cfg.MaxEntries, maxBytes)
		slog.Info("cache backend: memory", "max_entries", cfg.MaxEntries, "max_size_bytes", maxBytes)
		return NewMemoryBackend(store), nil

	case "disk":
		d := cfg.Disk
		backend, err := NewDiskBackend(d.Directory, d.MaxSizeBytes, d.Compress, d.CleanupInterval)
		if err != nil {
			return nil, fmt.Errorf("disk cache: %w", err)
		}
		slog.Info("cache backend: disk", "directory", d.Directory, "max_size", d.MaxSizeBytes)
		return backend, nil

	case "s3":
		s := cfg.S3
		backend := NewS3Backend(s.Bucket, s.Prefix, s.Region, s.AccessKeyID, s.SecretAccessKey, s.Compress, s.Timeout)
		slog.Info("cache backend: s3", "bucket", s.Bucket, "region", s.Region)
		return backend, nil

	case "azure-blob":
		a := cfg.AzureBlob
		backend, err := NewAzBlobBackend(a.ConnectionString, a.Container, a.Prefix, a.Compress, a.Timeout)
		if err != nil {
			return nil, fmt.Errorf("azure blob cache: %w", err)
		}
		slog.Info("cache backend: azure-blob", "container", a.Container)
		return backend, nil

	case "gcs":
		g := cfg.GCS
		backend, err := NewGCSBackend(g.Bucket, g.Prefix, g.CredentialsFile, g.Compress, g.Timeout)
		if err != nil {
			return nil, fmt.Errorf("gcs cache: %w", err)
		}
		slog.Info("cache backend: gcs", "bucket", g.Bucket)
		return backend, nil

	case "redis":
		// Mode single, cluster or sentinel, over TLS when tls is true; a
		// TLS connection that fails is an error here, never plaintext.
		r := cfg.Redis
		backend, err := NewRedisBackendFromConfig(r)
		if err != nil {
			return nil, fmt.Errorf("redis cache: %w", err)
		}
		slog.Info("cache backend: redis", "mode", r.Mode, "address", r.Address, "addresses", r.Addresses, "tls", r.TLS)
		return backend, nil

	default:
		return nil, fmt.Errorf("unknown cache backend %q (supported: memory, disk, s3, azure-blob, gcs, redis)", cfg.Backend)
	}
}

// NewSemanticBackend creates a SemanticBackend from config.
// Returns a MemorySemanticBackend wrapping a new SemanticStore if backend is "memory" or unset.
func NewSemanticBackend(cfg config.SemanticCacheConfig) (SemanticBackend, error) {
	switch cfg.Backend {
	case "", "memory":
		maxBytes := storeLimit("cache.semantic.max_size_bytes", cfg.MaxSizeBytes)
		store := NewSemanticStoreWithMaxBytes(cfg.MaxEntries, maxBytes)
		slog.Info("semantic cache backend: memory", "max_entries", cfg.MaxEntries, "max_size_bytes", maxBytes)
		return NewMemorySemanticBackend(store), nil

	case "trajectdb":
		t := cfg.TrajectDB
		backend, err := NewTrajectDBBackend(t.URL, t.Database, t.Table, t.APIKey, t.Timeout)
		if err != nil {
			return nil, fmt.Errorf("TrajectDB semantic cache: %w", err)
		}
		slog.Info("semantic cache backend: TrajectDB", "url", t.URL, "database", t.Database, "table", t.Table)
		return backend, nil

	default:
		return nil, fmt.Errorf("unknown semantic cache backend %q (supported: memory, trajectdb)", cfg.Backend)
	}
}
