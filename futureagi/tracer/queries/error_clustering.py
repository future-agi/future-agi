"""
Error clustering database operations using append-only approach.
Handles cluster creation, matching, and centroid management in TrajectDB.
"""

import hashlib
from typing import Any

import structlog
from django.db import transaction

# Activity-aware stub: used inside Temporal trace-clustering activities.
from tfc.ee_stub import _ee_activity_stub as _ee_stub

try:
    from ee.agenthub.traceerroragent.error_cluster import ErrorEmbeddingClusterer
except ImportError:
    ErrorEmbeddingClusterer = _ee_stub("ErrorEmbeddingClusterer")
from tracer.models.project import Project
from tracer.models.trace_error_analysis import (
    ErrorClusterTraces,
    TraceErrorDetail,
    TraceErrorGroup,
)
from tracer.services.trajectdb import clustering_tables
from tracer.services.trajectdb.client import get_trajectdb_client

logger = structlog.get_logger(__name__)


class ErrorClusteringDB:
    """Database operations for append-only error clustering."""

    def __init__(self, euclidean_threshold: float = 0.6):
        self.euclidean_threshold = euclidean_threshold
        self.table_name = clustering_tables.ERROR_EMBEDDINGS_TABLE

    def ensure_centroid_table(self):
        """Ensure the cluster_centroids table exists in TrajectDB."""
        clustering_tables.ensure_centroid_table(get_trajectdb_client())

    def ensure_error_embeddings_table(self):
        """Ensure the error_embeddings table exists in TrajectDB."""
        clustering_tables.ensure_error_embeddings_table(get_trajectdb_client())

    def cluster_unclustered_errors(
        self,
        project_id: str,
        include_singletons: bool = True,
        min_cluster_size: int = 2,
        min_samples: int = 1,
    ) -> dict[str, Any]:
        """
        Cluster only unclustered errors using append-only approach.

        1. Fetch unclustered embeddings
        2. Try to match each to existing clusters (soft matching)
        3. Run HDBSCAN only on unmatched errors
        4. Create new clusters for HDBSCAN results
        5. Mark embeddings as clustered

        Returns:
            Dict with 'matched_to_existing', 'new_clusters', 'errors' keys
        """

        # Use ErrorEmbeddingClusterer for helper methods
        clusterer = ErrorEmbeddingClusterer(
            euclidean_threshold=self.euclidean_threshold,
            min_cluster_size=min_cluster_size,
            min_samples=min_samples,
        )

        result = {
            "matched_to_existing": 0,
            "new_clusters": 0,
            "errors": [],
        }

        try:
            # Ensure centroid table exists
            self.ensure_centroid_table()

            self.ensure_error_embeddings_table()

            # 1. Get unclustered embeddings from TrajectDB
            unclustered = self.get_unclustered_embeddings(project_id)
            if not unclustered:
                return result

            # 2. Get existing cluster centroids
            existing_clusters = self.get_existing_cluster_centroids(project_id)
            project_org_id = Project.objects.filter(id=project_id).values_list(
                "organization_id", flat=True
            ).first()

            # 3. Try to match unclustered errors to existing clusters
            unmatched = []
            committed_embedding_ids: list[str] = []

            for emb_data in unclustered:
                if (
                    emb_data.get("organization_id")
                    and project_org_id
                    and str(emb_data["organization_id"]) != str(project_org_id)
                ):
                    # A stale embedding with a foreign organization is left
                    # unclustered for quarantine and retry. It must never be
                    # attached to this project's cluster.
                    result["errors"].append(
                        f"embedding {emb_data.get('id')} organization mismatch"
                    )
                    continue
                error_detail_pk = emb_data["error_detail_pk"]
                vector = emb_data["vector"]
                family = emb_data["family"]

                # Only match within same family
                family_clusters = existing_clusters.get(family, [])

                best_cluster = None
                best_distance = float("inf")

                for cluster in family_clusters:
                    distance = clusterer._euclidean_distance(
                        vector, cluster["centroid"]
                    )
                    if distance < self.euclidean_threshold and distance < best_distance:
                        best_cluster = cluster
                        best_distance = distance

                if best_cluster:
                    # Add to existing cluster
                    committed_id = self.add_to_existing_cluster(
                        cluster_id=best_cluster["cluster_id"],
                        error_detail_pk=error_detail_pk,
                        vector=vector,
                        clusterer=clusterer,
                        project_id=project_id,
                        embedding_id=str(emb_data.get("id")) if emb_data.get("id") else None,
                    )
                    if committed_id:
                        committed_embedding_ids.append(committed_id)
                        result["matched_to_existing"] += 1
                    else:
                        unmatched.append(emb_data)
                else:
                    unmatched.append(emb_data)

            # 4. Cluster unmatched errors using HDBSCAN
            unmatched_list = unmatched if isinstance(unmatched, list) else []
            if unmatched_list:
                new_embedding_ids = self.cluster_unmatched_errors(
                    unmatched_list,
                    project_id,
                    include_singletons,
                    clusterer,
                )
                committed_embedding_ids.extend(new_embedding_ids)
                result["new_clusters"] = len(new_embedding_ids)

            # 5. Mark all processed embeddings as clustered
            if committed_embedding_ids:
                self.mark_embeddings_as_clustered(
                    committed_embedding_ids, project_id
                )

        except Exception as e:
            logger.exception(f"Error in clustering: {str(e)}")
            result["errors"].append(str(e))

        return result

    def get_unclustered_embeddings(self, project_id: str) -> list[dict[str, Any]]:
        """Fetch embeddings marked as unclustered from TrajectDB."""

        clusterer = ErrorEmbeddingClusterer()

        rows = clustering_tables.read_rows(
            get_trajectdb_client(),
            f"""
            SELECT organization_id, id, vector, error_detail_pk, error_id, trace_id, category
            FROM {self.table_name}
            WHERE project_id = {{project_id:String}}
            AND clustered = 0
            AND is_deleted = 0
            AND vector IS NOT NULL
            ORDER BY id DESC
            LIMIT 1000
            """,
            {"project_id": project_id},
        )
        embeddings = []
        for row in rows:
            # Older test doubles and pre-W5C mirrors omitted organization_id.
            if len(row) == 7:
                organization_id, row_id, vector, error_detail_pk, error_id, trace_id, category = row
            else:
                organization_id = ""
                row_id, vector, error_detail_pk, error_id, trace_id, category = row
            embeddings.append(
                {
                    "organization_id": organization_id,
                    "id": row_id,
                    "vector": vector,
                    "error_detail_pk": error_detail_pk,
                    "error_id": error_id,
                    "trace_id": trace_id,
                    "family": clusterer._normalize_category_family(category),
                    "category": category,
                }
            )
        return embeddings

    def get_existing_cluster_centroids(self, project_id: str) -> dict[str, list[dict]]:
        """Get centroids of existing clusters from the TrajectDB centroid table."""

        clusters_by_family: dict[Any, Any] = {}

        rows = clustering_tables.read_rows(
            get_trajectdb_client(),
            f"""
            SELECT cluster_id, centroid, member_count, family
            FROM {clustering_tables.CENTROIDS_TABLE}
            WHERE project_id = {{project_id:String}}
            AND is_deleted = 0
            AND centroid IS NOT NULL
            ORDER BY last_updated DESC
            """,
            {"project_id": project_id},
        )
        for cluster_id, centroid, member_count, family in rows:
            if family not in clusters_by_family:
                clusters_by_family[family] = []

            clusters_by_family[family].append(
                {
                    "cluster_id": cluster_id,
                    "centroid": centroid,
                    "count": member_count,
                }
            )

        return clusters_by_family

    def add_to_existing_cluster(
        self,
        cluster_id: str,
        error_detail_pk: str,
        vector: list[float],
        clusterer,
        *,
        project_id: str | None = None,
        embedding_id: str | None = None,
    ) -> str | None:
        """Add an error to an existing cluster and update centroid."""

        try:
            cluster_query = TraceErrorGroup.objects.filter(cluster_id=cluster_id)
            if project_id is None:
                project_ids = list(
                    cluster_query.values_list("project_id", flat=True)[:2]
                )
                if len(project_ids) != 1:
                    return None
                project_id = str(project_ids[0])
            cluster = cluster_query.filter(project_id=project_id).first()
            if cluster is None:
                return None

            details = TraceErrorDetail.objects.filter(
                id=error_detail_pk, analysis__project_id=project_id
            )
            detail = details.select_related("analysis").first()
            if detail is None:
                return None
            resolved_project_id = str(detail.analysis.project_id)
            if project_id is not None and resolved_project_id != str(project_id):
                return None

            with transaction.atomic():
                # Use trace_id directly; ClickHouse-only traces have no PG row.
                tid = detail.analysis.trace_id
                span_ids = detail.location_spans or [None]
                if all(
                    ErrorClusterTraces.objects.filter(
                        cluster=cluster, trace_id=tid, span_id=span_id
                    ).exists()
                    for span_id in span_ids
                ):
                    # A retry after a successful cluster write but before the
                    # embedding acknowledgement is already committed.
                    return embedding_id or str(error_detail_pk)
                junction_entries = [
                    ErrorClusterTraces(
                        cluster=cluster, trace_id=tid, span_id=span_id
                    )
                    for span_id in span_ids
                ]
                if junction_entries:
                    ErrorClusterTraces.objects.bulk_create(
                        junction_entries, ignore_conflicts=True
                    )

                if detail.error_id and detail.error_id not in cluster.error_ids:
                    cluster.error_ids.append(detail.error_id)
                cluster.error_count += 1
                cluster.total_events = (cluster.total_events or 0) + len(
                    detail.location_spans or []
                )
                cluster.unique_traces = cluster.clusters.values("trace").distinct().count()
                if cluster.first_seen is None or detail.created_at < cluster.first_seen:
                    cluster.first_seen = detail.created_at
                if cluster.last_seen is None or detail.created_at > cluster.last_seen:
                    cluster.last_seen = detail.created_at

                client = get_trajectdb_client()
                rows = clustering_tables.read_rows(
                    client,
                    f"""
                    SELECT centroid, member_count, _version
                    FROM {clustering_tables.CENTROIDS_TABLE}
                    WHERE project_id = {{project_id:String}}
                    AND cluster_id = {{cluster_id:String}}
                    AND is_deleted = 0
                    """,
                    {"project_id": resolved_project_id, "cluster_id": cluster_id},
                )
                if rows:
                    old_centroid, old_member_count, old_version = rows[0]
                    new_centroid = clusterer._update_centroid_incremental(
                        old_centroid, vector, old_member_count
                    )
                else:
                    new_centroid, old_member_count, old_version = vector, 0, 0
                # Persist Django-side membership before the external centroid
                # write. If the centroid write fails, atomic() rolls this back
                # and the embedding remains eligible for retry.
                cluster.save()
                clustering_tables.write_centroid(
                    client,
                    project_id=resolved_project_id,
                    cluster_id=cluster_id,
                    family=clusterer._normalize_category_family(cluster.error_type),
                    centroid=new_centroid,
                    member_count=old_member_count + 1,
                    after_version=old_version,
                )

            return embedding_id or str(error_detail_pk)

        except Exception as e:
            logger.exception(f"Failed to add to cluster {cluster_id}: {str(e)}")
            return None

    def cluster_unmatched_errors(
        self,
        unmatched: list[dict],
        project_id: str,
        include_singletons: bool,
        clusterer,
    ) -> list[str]:
        """Run HDBSCAN on unmatched errors to form new clusters."""
        try:
            import hdbscan
        except ImportError:
            logger.error("HDBSCAN not available, skipping clustering")
            return []

        # Group by family for clustering
        by_family: dict[Any, Any] = {}
        for emb in unmatched:
            family = emb["family"]
            if family not in by_family:
                by_family[family] = []
            by_family[family].append(emb)

        committed_embedding_ids: list[str] = []

        for family, family_embeddings in by_family.items():
            if len(family_embeddings) < 2:
                # Create singleton cluster if requested
                if include_singletons:
                    emb = family_embeddings[0]
                    cluster_id = self.create_new_cluster(
                        project_id=project_id,
                        error_detail_pks=[emb["error_detail_pk"]],
                        vectors=[emb["vector"]],
                        family=family,
                        clusterer=clusterer,
                        embedding_ids=[str(emb["id"])] if emb.get("id") else [],
                        return_embedding_ids=True,
                    )
                    if cluster_id:
                        committed_embedding_ids.extend(cluster_id)
                continue

            # Extract vectors for HDBSCAN
            vectors = [e["vector"] for e in family_embeddings]
            pks = [e["error_detail_pk"] for e in family_embeddings]

            # Run HDBSCAN
            clusterer_hdbscan = hdbscan.HDBSCAN(
                min_cluster_size=clusterer.min_cluster_size,
                min_samples=clusterer.min_samples,
                metric=clusterer.metric,
                cluster_selection_epsilon=0.0,
                cluster_selection_method="eom",
            )

            labels = clusterer_hdbscan.fit_predict(vectors)

            # Group by cluster label
            clusters: dict[Any, Any] = {}
            for i, label in enumerate(labels):
                if label == -1 and not include_singletons:
                    continue  # Skip noise if not including singletons

                if label not in clusters:
                    clusters[label] = {"pks": [], "vectors": []}

                clusters[label]["pks"].append(pks[i])
                clusters[label]["vectors"].append(vectors[i])

            # Create new clusters
            for _label, cluster_data in clusters.items():
                cluster_id = self.create_new_cluster(
                    project_id=project_id,
                    error_detail_pks=cluster_data["pks"],
                    vectors=cluster_data["vectors"],
                    family=family,
                    clusterer=clusterer,
                    embedding_ids=[
                        str(emb["id"])
                        for emb in family_embeddings
                        if emb["error_detail_pk"] in cluster_data["pks"] and emb.get("id")
                    ],
                    return_embedding_ids=True,
                )
                if cluster_id:
                    committed_embedding_ids.extend(cluster_id)

        return committed_embedding_ids

    def create_new_cluster(
        self,
        project_id: str,
        error_detail_pks: list[str],
        vectors: list[list[float]],
        family: str,
        clusterer,
        *,
        embedding_ids: list[str] | None = None,
        return_embedding_ids: bool = False,
    ) -> str | list[str] | None:
        """Create a new TraceErrorGroup cluster."""

        try:
            # Generate stable cluster ID (MD5 used for non-security identifier generation only)
            base = f"{project_id}|{family}|{'|'.join(sorted(error_detail_pks))}"
            h = hashlib.md5(base.encode(), usedforsecurity=False).hexdigest()[:8]
            cluster_id = f"K-{h.upper()}"

            # Omit analysis__trace join so CH-only traces are not dropped.
            details = list(
                TraceErrorDetail.objects.filter(
                    id__in=error_detail_pks,
                    analysis__project_id=project_id,
                ).select_related("analysis")
            )

            if not details or len(details) != len(set(error_detail_pks)):
                return None

            # Compute centroid
            centroid = clusterer._compute_centroid(vectors)

            # Prepare cluster data
            error_ids = []
            total_events = 0
            combined_impact = "MEDIUM"
            order = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}

            # Collect trace-span pairs for junction table
            trace_span_pairs = []

            first_detail = None
            for detail in details:
                if not first_detail:
                    first_detail = detail

                if detail.error_id and detail.error_id not in error_ids:
                    error_ids.append(detail.error_id)

                total_events += len(detail.location_spans or [])

                # Collect trace-span pairs for later insertion
                trace_id = detail.analysis.trace_id
                if detail.location_spans:
                    for span_id in detail.location_spans:
                        trace_span_pairs.append((trace_id, span_id))
                else:
                    # Add trace without specific span
                    trace_span_pairs.append((trace_id, None))

                imp = detail.impact or "MEDIUM"
                if order.get(imp, 0) > order.get(combined_impact, 0):
                    combined_impact = imp

            # Create description
            first_detail_desc = first_detail.description if first_detail else None
            desc = (first_detail_desc or "").strip()
            title = desc.splitlines()[0][:200] if desc else f"Error cluster in {family}"

            # Get project and reject any stale detail whose analysis crossed
            # the project boundary before writing either store.
            project = Project.objects.get(id=project_id)
            if any(str(detail.analysis.project_id) != str(project.id) for detail in details):
                return None

            # Create the cluster
            with transaction.atomic():
                cluster, created = TraceErrorGroup.objects.get_or_create(
                    project=project,
                    cluster_id=cluster_id,
                    defaults={
                    "error_type": family,
                    "error_ids": error_ids,
                    "combined_impact": combined_impact,
                    "combined_description": title,
                    "error_count": len(details),
                    "total_events": total_events,
                    "unique_traces": 0,  # Will be updated after junction table entries
                    "unique_users": 0,  # TODO: track users if needed
                    "first_seen": (
                        min(d.created_at for d in details) if details else None
                    ),
                    "last_seen": (
                        max(d.created_at for d in details) if details else None
                    ),
                    },
                )

                # Create junction table entries
                junction_entries = []
                seen_pairs = set()  # To avoid duplicates

                for trace_id, span_id in trace_span_pairs:
                    pair = (trace_id, span_id)
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        junction_entries.append(
                            ErrorClusterTraces(
                                cluster=cluster, trace_id=trace_id, span_id=span_id
                            )
                        )

                # Bulk create junction entries
                if junction_entries:
                    ErrorClusterTraces.objects.bulk_create(
                        junction_entries, ignore_conflicts=True
                    )

                # Update unique_traces count
                cluster.unique_traces = cluster.clusters.values("trace").distinct().count()
                cluster.save(update_fields=["unique_traces"])

                clustering_tables.write_centroid(
                    get_trajectdb_client(),
                    project_id=project_id,
                    cluster_id=cluster_id,
                    family=family,
                    centroid=centroid,
                    member_count=len(details),
                )

            return embedding_ids if return_embedding_ids else cluster_id

        except Exception as e:
            logger.exception(f"Failed to create new cluster: {str(e)}")
            return None

    # Helper methods for junction table operations
    def get_cluster_traces(self, cluster_id: str) -> list[str]:
        """Get all trace IDs associated with a cluster via junction table."""
        return list(
            ErrorClusterTraces.objects.filter(cluster__cluster_id=cluster_id)
            .values_list("trace_id", flat=True)
            .distinct()
        )

    def get_cluster_spans(self, cluster_id: str) -> list[str]:
        """Get all span IDs associated with a cluster via junction table."""
        return list(
            ErrorClusterTraces.objects.filter(cluster__cluster_id=cluster_id)
            .exclude(span=None)
            .values_list("span_id", flat=True)
            .distinct()
        )

    def add_trace_to_cluster(
        self, cluster: TraceErrorGroup, trace, span_ids: list[str] | None = None
    ) -> int:
        """Add a trace and its spans to a cluster using bulk operations.
        Returns number of new entries that would be created (approximate).
        """
        junction_entries = []

        if span_ids:
            # Create entries for each span
            junction_entries = [
                ErrorClusterTraces(cluster=cluster, trace=trace, span_id=span_id)
                for span_id in span_ids
            ]
        else:
            # Create entry for trace without spans
            junction_entries = [
                ErrorClusterTraces(cluster=cluster, trace=trace, span=None)
            ]

        # Bulk create with ignore_conflicts to handle duplicates
        if junction_entries:
            ErrorClusterTraces.objects.bulk_create(
                junction_entries, ignore_conflicts=True
            )

        return len(junction_entries)

    def mark_embeddings_as_clustered(
        self, embedding_ids: list[str], project_id: str
    ) -> None:
        """Mark embeddings as clustered in TrajectDB.

        Appends each row again with ``clustered = 1`` and a higher version,
        which replaces the stored one.
        """

        if not embedding_ids:
            return

        try:
            client = get_trajectdb_client()
            result = client.query(
                f"""
                SELECT organization_id, project_id, error_detail_pk, id, error_id,
                    trace_id, category, family, vector, embedded_at,
                    metadata_json, _version
                FROM {self.table_name}
                WHERE project_id = {{project_id:String}}
                AND id IN {{ids:Array(String)}}
                AND is_deleted = 0
                """,
                {"project_id": project_id, "ids": embedding_ids},
                timeout_seconds=clustering_tables.VECTOR_READ_TIMEOUT_SECONDS,
            )
            rows = result.as_dicts()
            if not rows:
                logger.warning(
                    f"No embeddings found to mark as clustered for IDs: {embedding_ids[:5]}..."
                )
                return

            marked = client.insert_rows(
                self.table_name,
                [
                    {
                        **row,
                        "clustered": 1,
                        "_version": clustering_tables.next_version(row["_version"]),
                        "is_deleted": 0,
                    }
                    for row in rows
                ],
            )
            logger.info(
                f"Successfully marked {marked} embeddings as clustered in TrajectDB"
            )

        except Exception as e:
            logger.exception(f"Error marking embeddings as clustered: {str(e)}")
            # Don't fail the clustering process if marking fails
