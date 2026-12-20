"""ASCII-only email canonicalization and one-off renormalization helpers."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from django.db import transaction
from django.db.models.functions import Collate, Lower

from accounts.models import User


def canonicalize_email_ascii_only(email: str) -> str:
    """Fold ASCII A-Z to lowercase while leaving non-ASCII letters untouched."""
    stripped = email.strip()
    return "".join(chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch for ch in stripped)


def has_non_ascii(email: str) -> bool:
    return bool(email) and not email.isascii()


@dataclass(frozen=True)
class EmailUpdateItem:
    user_id: str
    previous_email: str
    target_email: str


@dataclass(frozen=True)
class RenormalizationPlan:
    scanned: int
    candidates: int
    already_canonical: int
    invalid: int
    updatable: tuple[EmailUpdateItem, ...]
    collisions: tuple[EmailUpdateItem, ...]

    def counts_summary(self, *, mode: str) -> dict[str, object]:
        return {
            "mode": mode,
            "scanned": self.scanned,
            "candidates": self.candidates,
            "already_canonical": self.already_canonical,
            "invalid": self.invalid,
            "updatable": len(self.updatable),
            "collisions": len(self.collisions),
        }


def _candidate_target_for_user(
    user: User, explicit_mappings: dict[str, str] | None
) -> str | None:
    uid = str(user.id)
    if explicit_mappings and uid in explicit_mappings:
        return explicit_mappings[uid]
    config = user.config if isinstance(user.config, dict) else {}
    original = config.get("original_invite_address")
    if isinstance(original, str) and original.strip():
        return original.strip()
    if has_non_ascii(user.email):
        folded = canonicalize_email_ascii_only(user.email)
        if folded != user.email:
            return folded
    return None


def _has_existing_db_collision(user_id: str, target_email: str) -> bool:
    if not target_email.isascii():
        return User.objects.exclude(id=user_id).filter(email=target_email).exists()
    return (
        User.objects.exclude(id=user_id)
        .alias(mailbox=Lower(Collate("email", "C")))
        .filter(mailbox=target_email.lower())
        .exists()
    )


def plan_non_ascii_email_renormalization(
    *, explicit_mappings: dict[str, str] | None = None
) -> RenormalizationPlan:
    """Build a collision-safe renormalization plan without mutating the database."""
    scanned = 0
    already_canonical = 0
    invalid = 0
    proposed: list[EmailUpdateItem] = []

    for user in User.objects.only("id", "email", "config").iterator(chunk_size=500):
        scanned += 1
        raw_target = _candidate_target_for_user(user, explicit_mappings)
        if raw_target is None:
            continue
        if not has_non_ascii(user.email) and not has_non_ascii(raw_target):
            continue
        if "@" not in raw_target:
            invalid += 1
            continue
        target_email = canonicalize_email_ascii_only(raw_target)
        if target_email == user.email:
            already_canonical += 1
            continue
        proposed.append(
            EmailUpdateItem(
                user_id=str(user.id),
                previous_email=user.email,
                target_email=target_email,
            )
        )

    target_counts: dict[str, int] = {}
    for item in proposed:
        target_counts[item.target_email] = target_counts.get(item.target_email, 0) + 1

    updatable: list[EmailUpdateItem] = []
    collisions: list[EmailUpdateItem] = []
    for item in proposed:
        if target_counts[item.target_email] > 1 or _has_existing_db_collision(
            item.user_id, item.target_email
        ):
            collisions.append(item)
        else:
            updatable.append(item)

    return RenormalizationPlan(
        scanned=scanned,
        candidates=len(proposed) + already_canonical + invalid,
        already_canonical=already_canonical,
        invalid=invalid,
        updatable=tuple(updatable),
        collisions=tuple(collisions),
    )


def plan_support_user_rekey(*, user_id: str, target_email: str) -> RenormalizationPlan:
    """Build a single-account renormalization plan for the support re-key workflow."""
    user = User.objects.get(id=user_id)
    cleaned_target = canonicalize_email_ascii_only(target_email)
    if "@" not in cleaned_target:
        return RenormalizationPlan(
            scanned=1,
            candidates=1,
            already_canonical=0,
            invalid=1,
            updatable=(),
            collisions=(),
        )
    if cleaned_target == user.email:
        return RenormalizationPlan(
            scanned=1,
            candidates=1,
            already_canonical=1,
            invalid=0,
            updatable=(),
            collisions=(),
        )
    item = EmailUpdateItem(
        user_id=str(user.id), previous_email=user.email, target_email=cleaned_target
    )
    if _has_existing_db_collision(item.user_id, item.target_email):
        return RenormalizationPlan(
            scanned=1,
            candidates=1,
            already_canonical=0,
            invalid=0,
            updatable=(),
            collisions=(item,),
        )
    return RenormalizationPlan(
        scanned=1,
        candidates=1,
        already_canonical=0,
        invalid=0,
        updatable=(item,),
        collisions=(),
    )


def apply_non_ascii_email_renormalization(
    plan: RenormalizationPlan,
    *,
    backup_path: Path,
) -> tuple[int, bool]:
    """Write a pre-change backup, apply non-colliding updates, and verify readback."""
    backup_payload = {
        "created_at": datetime.now(UTC).isoformat(),
        "record_count": len(plan.updatable),
        "collision_count": len(plan.collisions),
        "records": [
            {
                "user_id": item.user_id,
                "previous_email": item.previous_email,
                "target_email": item.target_email,
            }
            for item in plan.updatable
        ],
    }
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path.write_text(json.dumps(backup_payload, indent=2, ensure_ascii=False))

    updated = 0
    if plan.updatable:
        with transaction.atomic():
            for item in plan.updatable:
                rows = User.objects.filter(
                    id=item.user_id,
                    email=item.previous_email,
                ).update(email=item.target_email)
                updated += rows

    readback_ok = verify_renormalization_readback(plan)
    return updated, readback_ok


def verify_renormalization_readback(plan: RenormalizationPlan) -> bool:
    """Verify every applied account reads back with its expected canonical email."""
    if not plan.updatable:
        return True
    expected = {item.user_id: item.target_email for item in plan.updatable}
    actual = {
        str(uid): email
        for uid, email in User.objects.filter(id__in=list(expected)).values_list(
            "id", "email"
        )
    }
    return actual == expected
