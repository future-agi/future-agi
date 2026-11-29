"""Agreement statistics from a sparse matrix of (judge, reference) counts."""

from collections import Counter
from dataclasses import dataclass, field


def _cohens_kappa(matrix):
    """Raw Cohen's kappa; preserve the queue metric's single-class convention."""
    n = sum(matrix.values())
    if not n:
        return None
    judge_counts = Counter()
    human_counts = Counter()
    matches = 0
    for (judge, human), count in matrix.items():
        judge_counts[judge] += count
        human_counts[human] += count
        if judge == human:
            matches += count
    # Cross-multiply to avoid cancellation when expected agreement is near 1.
    expected = sum(count * human_counts[value] for value, count in judge_counts.items())
    return (matches * n - expected) / (n * n - expected) if expected < n * n else 1.0


@dataclass
class AgreementCounts:
    matrix: Counter = field(default_factory=Counter)
    excluded: Counter = field(default_factory=Counter)

    def add(self, judge, human, reason):
        if reason:
            self.excluded[reason] += 1
        else:
            self.matrix[judge, human] += 1

    def report(self):
        n = sum(self.matrix.values())
        matches = sum(v for (judge, human), v in self.matrix.items() if judge == human)
        return {
            "n": n,
            "accuracy": matches / n if n else None,
            "kappa": _cohens_kappa(self.matrix),
            "confusion_matrix": [
                {"judge": judge, "human": human, "count": count}
                for (judge, human), count in sorted(self.matrix.items())
            ],
            "excluded": dict(sorted(self.excluded.items())),
        }
