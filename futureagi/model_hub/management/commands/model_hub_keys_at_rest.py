"""Inspect, encrypt, repair, or revert model-hub provider keys at rest."""

import base64

from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from model_hub.services import key_at_rest

KEY_TARGETS = (
    ("ApiKey", "key", "organization_id"),
    ("ApiKey", "config_json", "organization_id"),
    ("SecretModel", "key", "organization_id"),
    ("CustomAIModel", "key_config", "organization_id"),
)


def _legacy_salt() -> bytes:
    from tfc.settings import settings as tfc_settings

    secret = getattr(tfc_settings, "SECRET_KEY", None) or settings.SECRET_KEY
    return str(secret)[:16].encode()


def _legacy_salts() -> tuple[bytes, ...]:
    from tfc.settings import settings as tfc_settings

    salts = []
    for candidate in (
        getattr(tfc_settings, "SECRET_KEY", None),
        getattr(settings, "SECRET_KEY", None),
    ):
        if candidate:
            encoded = str(candidate)[:16].encode()
            if encoded not in salts:
                salts.append(encoded)
    return tuple(salts)


def _decode_legacy_base64(value):
    """Decode a legacy base64-stored secret, stripping the 16-byte SECRET_KEY salt when present."""
    if (
        not isinstance(value, str)
        or not value
        or value.startswith(key_at_rest.ENCRYPTED_PREFIX)
    ):
        return None
    try:
        raw = base64.b64decode(value.encode("utf-8"), validate=True)
    except Exception:  # noqa: BLE001
        return None
    for salt in _legacy_salts():
        if raw.startswith(salt):
            raw = raw[len(salt) :]
            break
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _encode_legacy_secret(clear: str) -> str:
    """Encode a plaintext secret in the exact 16-byte salted base64 format read by ApiKey.decrypt_key."""
    return base64.b64encode(_legacy_salt() + clear.encode("utf-8")).decode("utf-8")


def _unwrap_enc_token(value):
    """If value is a legacy (salted or unsalted) base64 wrapper around a valid enc:: token, return the inner token."""
    decoded = _decode_legacy_base64(value)
    if not decoded or not decoded.startswith(key_at_rest.ENCRYPTED_PREFIX):
        return None
    status, _ = key_at_rest.read(decoded)
    if status == key_at_rest.CIPHERTEXT:
        return decoded
    return None


def _scan_value(value):
    """Return (legacy_count, encrypted_count, unreadable_count, wrapped_count) for a string or JSON tree."""
    if value is None or value == "":
        return 0, 0, 0, 0
    if isinstance(value, str):
        if _unwrap_enc_token(value) is not None:
            return 0, 0, 1, 1
        status, _ = key_at_rest.read(value)
        if status == key_at_rest.CIPHERTEXT:
            return 0, 1, 0, 0
        if status == key_at_rest.UNREADABLE:
            return 0, 0, 1, 0
        return 1, 0, 0, 0
    if isinstance(value, dict):
        leg = enc = unr = wrp = 0
        for v in value.values():
            a, b, c, d = _scan_value(v)
            leg += a
            enc += b
            unr += c
            wrp += d
        return leg, enc, unr, wrp
    if isinstance(value, list):
        leg = enc = unr = wrp = 0
        for item in value:
            a, b, c, d = _scan_value(item)
            leg += a
            enc += b
            unr += c
            wrp += d
        return leg, enc, unr, wrp
    return 0, 0, 0, 0


def _repair_value(value):
    """Unwrap any salted or unsalted base64-wrapped valid enc:: tokens in a string or JSON tree."""
    if isinstance(value, str):
        unwrapped = _unwrap_enc_token(value)
        if unwrapped is not None:
            return unwrapped, True
        return value, False
    if isinstance(value, dict):
        changed = False
        out = {}
        for k, v in value.items():
            rv, ch = _repair_value(v)
            out[k] = rv
            changed = changed or ch
        return out, changed
    if isinstance(value, list):
        changed = False
        out_list = []
        for item in value:
            rv, ch = _repair_value(item)
            out_list.append(rv)
            changed = changed or ch
        return out_list, changed
    return value, False


def _encrypt_value(value):
    """Decode legacy salted-base64 leaves to plaintext before encrypting into enc:: Fernet tokens."""
    if isinstance(value, str):
        if not value or value.startswith(key_at_rest.ENCRYPTED_PREFIX):
            return value, False
        unwrapped = _unwrap_enc_token(value)
        if unwrapped is not None:
            return unwrapped, True
        decoded = _decode_legacy_base64(value)
        plaintext = decoded if decoded is not None else value
        return key_at_rest.encrypt(plaintext), True
    if isinstance(value, dict):
        changed = False
        out = {}
        for k, v in value.items():
            ev, ch = _encrypt_value(v)
            out[k] = ev
            changed = changed or ch
        return out, changed
    if isinstance(value, list):
        changed = False
        out_list = []
        for item in value:
            ev, ch = _encrypt_value(item)
            out_list.append(ev)
            changed = changed or ch
        return out_list, changed
    return value, False


def _to_legacy_value(value):
    """Revert enc:: Fernet tokens back to properly 16-byte salted legacy base64."""
    if isinstance(value, str):
        if value.startswith(key_at_rest.ENCRYPTED_PREFIX):
            status, clear = key_at_rest.read(value)
            if status == key_at_rest.CIPHERTEXT:
                return _encode_legacy_secret(clear), True
        return value, False
    if isinstance(value, dict):
        changed = False
        out = {}
        for k, v in value.items():
            rv, ch = _to_legacy_value(v)
            out[k] = rv
            changed = changed or ch
        return out, changed
    if isinstance(value, list):
        changed = False
        out_list = []
        for item in value:
            rv, ch = _to_legacy_value(item)
            out_list.append(rv)
            changed = changed or ch
        return out_list, changed
    return value, False


class Command(BaseCommand):
    help = "Check, encrypt, repair wrapped tokens, or revert model-hub provider keys."

    def add_arguments(self, parser):
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument(
            "--check",
            action="store_true",
            help="Count legacy, encrypted, unreadable, and wrapped provider keys.",
        )
        action.add_argument(
            "--encrypt",
            action="store_true",
            help="Encrypt legacy provider keys (decoded plaintext) using the configured Fernet key.",
        )
        action.add_argument(
            "--repair-wrapped",
            action="store_true",
            help="Unwrap legacy base64 wrappers (salted or unsalted) around valid enc:: Fernet tokens.",
        )
        action.add_argument(
            "--to-legacy",
            action="store_true",
            help="Revert encrypted enc:: tokens back to salted legacy base64 encoding. Needs --confirm.",
        )
        parser.add_argument(
            "--confirm",
            action="store_true",
            help="Confirm mutating --repair-wrapped or --to-legacy operations.",
        )

    def handle(self, *args, **options):
        if options["check"]:
            legacy = encrypted = unreadable = wrapped = checked = 0
            for model_name, field_name, _ in KEY_TARGETS:
                model = apps.get_model("model_hub", model_name)
                for row in model._base_manager.all().iterator(chunk_size=500):
                    val = getattr(row, field_name)
                    if not val:
                        continue
                    checked += 1
                    leg, enc, unr, wrp = _scan_value(val)
                    legacy += leg
                    encrypted += enc
                    unreadable += unr
                    wrapped += wrp
            self.stdout.write(
                f"model_hub keys at rest: {checked} checked, {legacy} legacy, "
                f"{encrypted} encrypted, {unreadable} unreadable, {wrapped} wrapped."
            )
            if unreadable or wrapped:
                raise CommandError(
                    f"model_hub keys at rest check failed: {unreadable} unreadable, {wrapped} wrapped."
                )
            return

        if options["repair_wrapped"]:
            problem = key_at_rest.key_problem()
            if problem:
                raise CommandError(
                    f"Cannot verify wrapped tokens while encryption key is {problem}."
                )
            found = 0
            repaired = 0
            for model_name, field_name, org_field in KEY_TARGETS:
                model = apps.get_model("model_hub", model_name)
                for row in model._base_manager.all().iterator(chunk_size=500):
                    val = getattr(row, field_name)
                    if not val:
                        continue
                    new_val, changed = _repair_value(val)
                    if not changed:
                        continue
                    found += 1
                    if options["confirm"]:
                        model._base_manager.filter(pk=row.pk).update(
                            **{field_name: new_val}
                        )
                        repaired += 1
                    else:
                        self.stdout.write(
                            f"model_hub keys at rest: wrapped {model_name} {row.pk} "
                            f"(organization {getattr(row, org_field, None)}) {field_name}"
                        )
            if options["confirm"]:
                self.stdout.write(
                    f"model_hub keys at rest: {repaired} row(s) repaired."
                )
            else:
                self.stdout.write(
                    f"model_hub keys at rest: {found} wrapped row(s) found; pass --confirm to repair."
                )
            return

        if options["encrypt"]:
            problem = key_at_rest.key_problem()
            if problem:
                raise CommandError(
                    f"Cannot encrypt provider keys while encryption key is {problem}."
                )
            encrypted = 0
            for model_name, field_name, _ in KEY_TARGETS:
                model = apps.get_model("model_hub", model_name)
                for row in model._base_manager.all().iterator(chunk_size=500):
                    val = getattr(row, field_name)
                    if not val:
                        continue
                    new_val, changed = _encrypt_value(val)
                    if not changed:
                        continue
                    model._base_manager.filter(pk=row.pk).update(
                        **{field_name: new_val}
                    )
                    encrypted += 1
            self.stdout.write(f"model_hub keys at rest: {encrypted} row(s) encrypted.")
            return

        if not options["confirm"]:
            raise CommandError("--to-legacy requires --confirm.")
        reverted = 0
        for model_name, field_name, _ in KEY_TARGETS:
            model = apps.get_model("model_hub", model_name)
            for row in model._base_manager.all().iterator(chunk_size=500):
                val = getattr(row, field_name)
                if not val:
                    continue
                new_val, changed = _to_legacy_value(val)
                if changed:
                    model._base_manager.filter(pk=row.pk).update(
                        **{field_name: new_val}
                    )
                    reverted += 1
        self.stdout.write(
            f"model_hub keys at rest: {reverted} row(s) reverted to legacy format."
        )
