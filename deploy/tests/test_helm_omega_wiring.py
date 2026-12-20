"""Verify Helm wiring for Omega backend, worker, bootstrap, frontend, and NetworkPolicy."""

from __future__ import annotations

import copy
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CHART = REPO_ROOT / "deploy" / "helm" / "futureagi"
HACK_DIR = CHART / "hack"
if str(HACK_DIR) not in sys.path:
    sys.path.insert(0, str(HACK_DIR))

import rendered_omega_checks as roc


# helm template cannot read a generated FI_API_SECRET_PEPPER back, so the
# chart refuses to render without one ("API key pepper" in the chart README).
RENDER_ONLY_PEPPER = [
    "--set-string",
    "secrets.apiSecretPepper=render-only-test-pepper-never-applied-00",
]


def _helm_template(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "helm",
            "template",
            "futureagi",
            str(CHART),
            "-n",
            "futureagi",
            *RENDER_ONLY_PEPPER,
            *args,
        ],
        check=check,
        capture_output=True,
        text=True,
    )


def _load_docs(stdout: str) -> list[dict]:
    return [doc for doc in yaml.safe_load_all(stdout) if doc]


def _env_map(container: dict) -> dict[str, dict]:
    return {entry["name"]: entry for entry in container.get("env", [])}


@unittest.skipUnless(shutil.which("helm"), "helm binary not installed")
class TestHelmOmegaWiring(unittest.TestCase):
    def test_omega_enabled_wires_backend_workers_bootstrap_frontend_and_netpol(
        self,
    ) -> None:
        proc = _helm_template(
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "-f",
            str(CHART / "examples" / "ingress.yaml"),
            "-f",
            str(CHART / "ci" / "omega.yaml"),
        )
        docs = _load_docs(proc.stdout)
        errors = roc.check_omega(docs) + roc.check_sender_label("omega", docs)
        self.assertEqual(errors, [], "\n".join(errors))

        backend = next(
            d
            for d in docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-backend"
        )
        backend_container = next(
            c
            for c in backend["spec"]["template"]["spec"]["containers"]
            if c["name"] == "backend"
        )
        benv = _env_map(backend_container)
        self.assertEqual(
            benv["OMEGA_EE_INTERNAL_URL"]["value"],
            "https://omega-os.omega.svc:8443",
        )

        frontend = next(
            d
            for d in docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-frontend"
        )
        fenv = _env_map(frontend["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(fenv["VITE_OMEGA_CONSOLE"]["value"], "1")
        self.assertEqual(
            fenv["VITE_OMEGA_CONSOLE_URL"]["value"],
            "https://console.futureagi.example.com/omega/console/?embed=1",
        )

    def test_omega_disabled_omits_all_omega_objects_and_env(self) -> None:
        proc = _helm_template("-f", str(CHART / "examples" / "bundled.yaml"))
        docs = _load_docs(proc.stdout)
        errors = roc.check_omega_absent("bundled", docs) + roc.check_sender_label(
            "bundled", docs
        )
        self.assertEqual(errors, [], "\n".join(errors))
        self.assertNotIn("OMEGA_EE_INTERNAL_URL", proc.stdout)
        self.assertNotIn("OMEGA_EE_INTERNAL_TOKEN", proc.stdout)

    def test_omega_disabled_with_extra_env_from_pins_reserved_vars_blank(self) -> None:
        proc = _helm_template(
            "-f",
            str(CHART / "examples" / "bundled.yaml"),
            "--set",
            "config.extraEnvFrom[0].configMapRef.name=external-config",
        )
        docs = _load_docs(proc.stdout)
        errors = roc.check_omega_absent(
            "extra-env-from", docs
        ) + roc.check_sender_label("extra-env-from", docs)
        self.assertEqual(errors, [], "\n".join(errors))

        for kind, name, cname in (
            ("Deployment", "futureagi-backend", "backend"),
            ("Deployment", "futureagi-worker", "worker"),
            ("Job", "futureagi-bootstrap", "bootstrap"),
        ):
            doc = next(
                d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name
            )
            container = next(
                c
                for c in doc["spec"]["template"]["spec"]["containers"]
                if c["name"] == cname
            )
            env = _env_map(container)
            for reserved in roc.RESERVED_ENV:
                self.assertIn(reserved, env, f"{name} missing pin for {reserved}")
                self.assertEqual(env[reserved]["value"], "")

    def test_explicit_omega_ee_internal_url_and_token_render_on_backend_and_workers(
        self,
    ) -> None:
        proc = _helm_template(
            "-f",
            str(CHART / "examples" / "bundled.yaml"),
            "--set",
            "config.omegaEeInternalUrl=https://omega-ee.internal:8443",
            "--set",
            "secrets.omegaEeInternalToken=test-ee-internal-token",
        )
        docs = _load_docs(proc.stdout)
        for name, cname in (
            ("futureagi-backend", "backend"),
            ("futureagi-worker", "worker"),
        ):
            dep = next(
                d
                for d in docs
                if d["kind"] == "Deployment" and d["metadata"]["name"] == name
            )
            env = _env_map(
                next(
                    c
                    for c in dep["spec"]["template"]["spec"]["containers"]
                    if c["name"] == cname
                )
            )
            self.assertEqual(
                env["OMEGA_EE_INTERNAL_URL"]["value"],
                "https://omega-ee.internal:8443",
            )
            self.assertEqual(
                env["OMEGA_EE_INTERNAL_TOKEN"]["valueFrom"]["secretKeyRef"],
                {"name": "futureagi-secrets", "key": "OMEGA_EE_INTERNAL_TOKEN"},
            )
        secret = next(
            d
            for d in docs
            if d["kind"] == "Secret" and d["metadata"]["name"] == "futureagi-secrets"
        )
        self.assertIn("OMEGA_EE_INTERNAL_TOKEN", secret["data"])

    def test_validation_refuses_reserved_env_and_manual_sender_label(self) -> None:
        bad_env = _helm_template(
            "-f",
            str(CHART / "examples" / "bundled.yaml"),
            "--set",
            "backend.extraEnv.OMEGA_HOST_EVENTS_URL=https://evil.example/host/events",
            check=False,
        )
        self.assertNotEqual(bad_env.returncode, 0)
        self.assertIn("omega:", bad_env.stderr)

        bad_label = _helm_template(
            "-f",
            str(CHART / "examples" / "bundled.yaml"),
            "--set-string",
            r"backend.podLabels.omega\.futureagi\.ai/host-events-sender=true",
            check=False,
        )
        self.assertNotEqual(bad_label.returncode, 0)
        self.assertIn("omega.futureagi.ai/host-events-sender", bad_label.stderr)

    def test_gateway_host_events_keyring_uses_init_copy_empty_dir_0600_without_duplicates(
        self,
    ) -> None:
        base_args = (
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "-f",
            str(CHART / "examples" / "ingress.yaml"),
            "-f",
            str(CHART / "ci" / "omega.yaml"),
        )
        docs = _load_docs(_helm_template(*base_args).stdout)
        self.assertEqual(roc.check_omega(docs), [])
        gw = next(
            d
            for d in docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-omega-gateway"
        )
        pod_spec = gw["spec"]["template"]["spec"]
        container = pod_spec["containers"][0]
        env_names = [e["name"] for e in container["env"]]
        self.assertEqual(env_names.count("OMEGA_HOST_EVENTS_SECRETS_FILE"), 1)
        self.assertEqual(env_names.count("OMEGA_GATEWAY_HOST_EVENTS_KEY_ID"), 1)
        env = _env_map(container)
        self.assertEqual(
            env["OMEGA_HOST_EVENTS_SECRETS_FILE"]["value"],
            "/var/run/secrets/futureagi/omega-host-events/keyring.json",
        )
        self.assertEqual(
            env["OMEGA_GATEWAY_HOST_EVENTS_KEY_ID"]["value"],
            "fa-host-events-1",
        )

        # Main container mounts the memory emptyDir read-only (never a 0440 Secret directly).
        mount = next(
            m for m in container["volumeMounts"] if m["name"] == "omega-host-events"
        )
        self.assertEqual(
            mount["mountPath"],
            "/var/run/secrets/futureagi/omega-host-events",
        )
        self.assertTrue(mount["readOnly"])

        volumes = {v["name"]: v for v in pod_spec["volumes"]}
        self.assertEqual(volumes["omega-host-events"]["emptyDir"], {"medium": "Memory"})
        self.assertEqual(
            volumes["omega-host-events-raw"]["secret"]["secretName"],
            "omega-host-events",
        )
        self.assertEqual(
            volumes["omega-host-events-raw"]["secret"]["defaultMode"], 0o440
        )

        # Init container copies raw secret into emptyDir with mode 0600 (no group/other bits).
        prep = next(
            c
            for c in pod_spec["initContainers"]
            if c["name"] == "prepare-host-events-keyring"
        )
        script = prep["command"][2]
        self.assertIn("0o600", script)
        node_bin = shutil.which("node")
        if node_bin:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                raw_file = tmp_path / "secret"
                out_file = tmp_path / "keyring.json"
                raw_file.write_text("s" * 40, encoding="utf-8")
                adapted = script.replace(
                    "/var/run/secrets/futureagi/omega-host-events-raw/secret",
                    str(raw_file),
                ).replace(
                    "/var/run/secrets/futureagi/omega-host-events/keyring.json",
                    str(out_file),
                )
                subprocess.run(
                    [node_bin, "-e", adapted],
                    check=True,
                    env={
                        **os.environ,
                        "OMEGA_GATEWAY_HOST_EVENTS_KEY_ID": "fa-host-events-1",
                    },
                )
                self.assertEqual(out_file.stat().st_mode & 0o777, 0o600)
                parsed = json.loads(out_file.read_text(encoding="utf-8"))
                self.assertEqual(
                    parsed["schemaVersion"], "omega-host-events-secrets/v1"
                )
                self.assertEqual(
                    parsed["keys"],
                    [{"keyId": "fa-host-events-1", "secret": "s" * 40}],
                )

    def test_omega_host_events_and_internal_token_validation_rejects_invalid_config(
        self,
    ) -> None:
        base_args = (
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "-f",
            str(CHART / "examples" / "ingress.yaml"),
            "-f",
            str(CHART / "ci" / "omega.yaml"),
        )
        blank_token_key = _helm_template(
            *base_args,
            "--set",
            "omega.internalToken.existingSecret=omega-ee-internal-secret",
            "--set",
            "omega.internalToken.secretKey=",
            check=False,
        )
        self.assertNotEqual(blank_token_key.returncode, 0)
        self.assertIn(
            "omega.internalToken.secretKey is required",
            blank_token_key.stderr,
        )

        bad_kid = _helm_template(
            *base_args,
            "--set",
            "omega.hostEvents.keyId=bad key!",
            check=False,
        )
        self.assertNotEqual(bad_kid.returncode, 0)
        self.assertIn("omega.hostEvents.keyId must be", bad_kid.stderr)

    def test_omega_internal_token_existing_secret_renders_on_backend_and_workers(
        self,
    ) -> None:
        docs = _load_docs(
            _helm_template(
                "-f",
                str(CHART / "examples" / "external.yaml"),
                "-f",
                str(CHART / "examples" / "ingress.yaml"),
                "-f",
                str(CHART / "ci" / "omega.yaml"),
                "--set",
                "omega.internalToken.existingSecret=omega-ee-internal-secret",
                "--set",
                "omega.internalToken.secretKey=service-token",
            ).stdout
        )
        self.assertEqual(roc.check_omega(docs), [])
        for name, cname in (
            ("futureagi-backend", "backend"),
            ("futureagi-worker", "worker"),
        ):
            dep = next(
                d
                for d in docs
                if d["kind"] == "Deployment" and d["metadata"]["name"] == name
            )
            env = _env_map(
                next(
                    c
                    for c in dep["spec"]["template"]["spec"]["containers"]
                    if c["name"] == cname
                )
            )
            self.assertEqual(
                env["OMEGA_EE_INTERNAL_TOKEN"]["valueFrom"]["secretKeyRef"],
                {"name": "omega-ee-internal-secret", "key": "service-token"},
            )

    def test_console_bundle_image_is_opt_in_by_default_and_preserves_static_dir(
        self,
    ) -> None:
        base_args = [
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "-f",
            str(CHART / "examples" / "ingress.yaml"),
            "-f",
            str(CHART / "ci" / "omega.yaml"),
        ]
        proc = _helm_template(*base_args)
        docs = _load_docs(proc.stdout)
        errors = roc.check_omega(docs) + roc.check_sender_label("omega", docs)
        self.assertEqual(errors, [], "\n".join(errors))

        gw_dep = next(
            d
            for d in docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-omega-gateway"
        )
        pod_spec = gw_dep["spec"]["template"]["spec"]
        init_containers = {c["name"]: c for c in pod_spec.get("initContainers", [])}
        self.assertNotIn("copy-omega-console-bundle", init_containers)

        gw_c = next(c for c in pod_spec["containers"] if c["name"] == "omega-gateway")
        gw_env = _env_map(gw_c)
        self.assertNotIn("OMEGA_CONSOLE_STATIC_DIR", gw_env)
        gw_mounts = {m["name"]: m for m in gw_c["volumeMounts"]}
        self.assertNotIn("omega-console-static", gw_mounts)
        volumes = {v["name"]: v for v in pod_spec["volumes"]}
        self.assertNotIn("omega-console-static", volumes)

        # Existing installs using a gateway image with staticDir must not get a
        # shadowing emptyDir or bundle initContainer on upgrade.
        static_proc = _helm_template(
            *base_args,
            "--set",
            "omega.gateway.console.staticDir=/app/console-dist",
        )
        static_docs = _load_docs(static_proc.stdout)
        static_gw_dep = next(
            d
            for d in static_docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-omega-gateway"
        )
        static_pod = static_gw_dep["spec"]["template"]["spec"]
        static_inits = {c["name"]: c for c in static_pod.get("initContainers", [])}
        self.assertNotIn("copy-omega-console-bundle", static_inits)
        static_gw_c = next(
            c for c in static_pod["containers"] if c["name"] == "omega-gateway"
        )
        self.assertEqual(
            _env_map(static_gw_c)["OMEGA_CONSOLE_STATIC_DIR"]["value"],
            "/app/console-dist",
        )
        self.assertNotIn(
            "omega-console-static", {m["name"] for m in static_gw_c["volumeMounts"]}
        )
        self.assertNotIn(
            "omega-console-static", {v["name"] for v in static_pod["volumes"]}
        )

    def test_console_bundle_image_opt_in_wires_init_container_and_digest(
        self,
    ) -> None:
        base_args = [
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "-f",
            str(CHART / "examples" / "ingress.yaml"),
            "-f",
            str(CHART / "ci" / "omega.yaml"),
        ]
        proc = _helm_template(
            *base_args,
            "--set",
            "omega.gateway.console.bundleImage.repository=futureagiprimary/omega-ee/omega-console-static",
        )
        docs = _load_docs(proc.stdout)
        errors = roc.check_omega(docs) + roc.check_sender_label("omega", docs)
        self.assertEqual(errors, [], "\n".join(errors))

        gw_dep = next(
            d
            for d in docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-omega-gateway"
        )
        pod_spec = gw_dep["spec"]["template"]["spec"]
        init_containers = {c["name"]: c for c in pod_spec.get("initContainers", [])}
        self.assertIn("copy-omega-console-bundle", init_containers)
        init_c = init_containers["copy-omega-console-bundle"]
        self.assertEqual(
            init_c["image"],
            "us-central1-docker.pkg.dev/futureagiprimary/omega-ee/omega-console-static:1.0.0",
        )
        self.assertTrue(init_c["securityContext"]["readOnlyRootFilesystem"])
        init_env = _env_map(init_c)
        self.assertEqual(init_env["OMEGA_CONSOLE_TARGET_DIR"]["value"], "/out")
        self.assertEqual(
            init_env["OMEGA_CONSOLE_SOURCE_DIR"]["value"], "/srv/omega-console"
        )
        init_mounts = {m["name"]: m for m in init_c["volumeMounts"]}
        self.assertEqual(init_mounts["omega-console-static"]["mountPath"], "/out")

        gw_c = next(c for c in pod_spec["containers"] if c["name"] == "omega-gateway")
        gw_env = _env_map(gw_c)
        self.assertEqual(
            gw_env["OMEGA_CONSOLE_STATIC_DIR"]["value"], "/srv/omega-console"
        )
        gw_mounts = {m["name"]: m for m in gw_c["volumeMounts"]}
        self.assertEqual(
            gw_mounts["omega-console-static"]["mountPath"], "/srv/omega-console"
        )
        self.assertTrue(gw_mounts["omega-console-static"]["readOnly"])

        volumes = {v["name"]: v for v in pod_spec["volumes"]}
        self.assertIn("omega-console-static", volumes)
        self.assertIn("emptyDir", volumes["omega-console-static"])

        # Custom registry/repository/digest pin overrides cleanly.
        digest = "sha256:" + "a" * 64
        pinned = _helm_template(
            *base_args,
            "--set",
            "omega.gateway.console.bundleImage.registry=registry.example",
            "--set",
            "omega.gateway.console.bundleImage.repository=futureagi/omega-console-static",
            "--set",
            "omega.gateway.console.bundleImage.tag=v1.0.0",
            "--set",
            f"omega.gateway.console.bundleImage.digest={digest}",
        )
        pinned_docs = _load_docs(pinned.stdout)
        pinned_gw = next(
            d
            for d in pinned_docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-omega-gateway"
        )
        pinned_inits = {
            c["name"]: c
            for c in pinned_gw["spec"]["template"]["spec"].get("initContainers", [])
        }
        self.assertEqual(
            pinned_inits["copy-omega-console-bundle"]["image"],
            f"registry.example/futureagi/omega-console-static:v1.0.0@{digest}",
        )

    def test_console_bundle_image_validation_refusals(self) -> None:
        base_args = [
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "-f",
            str(CHART / "examples" / "ingress.yaml"),
            "-f",
            str(CHART / "ci" / "omega.yaml"),
        ]
        missing_tag = _helm_template(
            *base_args,
            "--set",
            "omega.gateway.console.bundleImage.repository=futureagi/omega-console-static",
            "--set",
            "omega.gateway.console.bundleImage.tag=",
            check=False,
        )
        self.assertNotEqual(missing_tag.returncode, 0)
        self.assertIn("needs tag or digest", missing_tag.stderr)

        bad_source = _helm_template(
            *base_args,
            "--set",
            "omega.gateway.console.bundleImage.repository=futureagi/omega-console-static",
            "--set",
            "omega.gateway.console.bundleImage.tag=v1.0.0",
            "--set",
            "omega.gateway.console.bundleImage.sourceDir=relative/dir",
            check=False,
        )
        self.assertNotEqual(bad_source.returncode, 0)
        self.assertIn("sourceDir must be an absolute path", bad_source.stderr)

        bad_static = _helm_template(
            *base_args,
            "--set",
            "omega.gateway.console.staticDir=relative/static",
            check=False,
        )
        self.assertNotEqual(bad_static.returncode, 0)
        self.assertIn("staticDir must be an absolute path", bad_static.stderr)


class TestHelmOmegaValuesSchema(unittest.TestCase):
    def test_values_schema_accepts_omega_host_events_and_internal_token(self) -> None:
        try:
            jsonschema = importlib.import_module("jsonschema")
        except ImportError:
            self.skipTest("jsonschema is not installed")

        schema = json.loads((CHART / "values.schema.json").read_text())
        values = yaml.safe_load((CHART / "values.yaml").read_text())
        jsonschema.Draft7Validator(schema).validate(values)

        configured = copy.deepcopy(values)
        configured["omega"]["internalToken"] = {
            "existingSecret": "omega-ee-internal-secret",
            "secretKey": "token",
        }
        configured["omega"]["hostEvents"]["existingSecret"] = "omega-host-events"
        configured["omega"]["hostEvents"]["keyId"] = "gw-key-1"
        jsonschema.Draft7Validator(schema).validate(configured)

        bad_token = copy.deepcopy(values)
        bad_token["omega"]["internalToken"]["unexpectedField"] = "nope"
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.Draft7Validator(schema).validate(bad_token)

        bad_dup_surface = copy.deepcopy(values)
        bad_dup_surface["omega"]["gateway"]["hostEventsKeyring"] = {
            "existingSecret": "omega-gateway-keyring",
        }
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.Draft7Validator(schema).validate(bad_dup_surface)

    def test_omega_gateway_wires_auth_revocation_redis_url_default_secret_and_override(
        self,
    ) -> None:
        base_args = [
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "-f",
            str(CHART / "examples" / "ingress.yaml"),
            "-f",
            str(CHART / "ci" / "omega.yaml"),
        ]

        # Default (external non-TLS Redis): defaults to stack Redis DB 0 URL and sets
        # OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD=on so cloud-mode gateway boots
        # with API-key assertion pooling ON by default.
        default_docs = _load_docs(_helm_template(*base_args).stdout)
        gw = next(
            d
            for d in default_docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-omega-gateway"
        )
        genv = _env_map(gw["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(
            genv["OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL"]["value"],
            "redis://redis.example.internal:6379/0",
        )
        self.assertEqual(
            genv["OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD"]["value"],
            "on",
        )
        self.assertNotIn("REDIS_PASSWORD", genv)

        # Default (bundled non-TLS Redis): also wires stack Redis DB 0 URL with pooling ON.
        bundled_docs = _load_docs(
            _helm_template(
                "-f",
                str(CHART / "examples" / "bundled.yaml"),
                "-f",
                str(CHART / "examples" / "ingress.yaml"),
                "-f",
                str(CHART / "ci" / "omega.yaml"),
            ).stdout
        )
        bgw = next(
            d
            for d in bundled_docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-omega-gateway"
        )
        benv = _env_map(bgw["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(
            benv["OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL"]["value"],
            "redis://:$(REDIS_PASSWORD)@futureagi-redis:6379/0",
        )
        self.assertIn("REDIS_PASSWORD", benv)
        self.assertEqual(
            benv["OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD"]["value"],
            "on",
        )

        # Explicit OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD=off: strict TLS opt-out leaves
        # non-TLS stack Redis unset and does not inject REDIS_PASSWORD.
        strict_docs = _load_docs(
            _helm_template(
                *base_args,
                "--set",
                "redis.existingSecret=stack-redis-secret",
                "--set",
                "omega.gateway.extraEnv.OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD=off",
            ).stdout
        )
        sgw_strict = next(
            d
            for d in strict_docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-omega-gateway"
        )
        senv_strict = _env_map(sgw_strict["spec"]["template"]["spec"]["containers"][0])
        self.assertNotIn("OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL", senv_strict)
        self.assertNotIn("REDIS_PASSWORD", senv_strict)
        self.assertEqual(
            senv_strict["OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD"]["value"],
            "off",
        )

        # Explicit empty OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL="" disables pooling without
        # enabling insecure cloud Redis.
        disabled_docs = _load_docs(
            _helm_template(
                *base_args,
                "--set",
                "omega.gateway.extraEnv.OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL=",
            ).stdout
        )
        dgw = next(
            d
            for d in disabled_docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-omega-gateway"
        )
        denv = _env_map(dgw["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(
            denv["OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL"]["value"],
            "",
        )
        self.assertNotIn("OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD", denv)

        # Non-TLS external Redis with password secret: injects REDIS_PASSWORD alongside default URL.
        non_tls_pw_docs = _load_docs(
            _helm_template(
                *base_args,
                "--set",
                "redis.existingSecret=stack-redis-secret",
            ).stdout
        )
        ntgw = next(
            d
            for d in non_tls_pw_docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-omega-gateway"
        )
        ntenv = _env_map(ntgw["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(
            ntenv["OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL"]["value"],
            "redis://:$(REDIS_PASSWORD)@redis.example.internal:6379/0",
        )
        self.assertEqual(
            ntenv["OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD"]["value"],
            "on",
        )
        self.assertEqual(
            ntenv["REDIS_PASSWORD"]["valueFrom"]["secretKeyRef"]["name"],
            "stack-redis-secret",
        )

        # Default (external Redis with TLS + password secret): injects REDIS_PASSWORD and rediss:// URL
        # WITHOUT setting OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD.
        tls_docs = _load_docs(
            _helm_template(
                *base_args,
                "--set",
                "redis.external.tls=true",
                "--set",
                "redis.existingSecret=stack-redis-secret",
            ).stdout
        )
        tgw = next(
            d
            for d in tls_docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-omega-gateway"
        )
        tenv = _env_map(tgw["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(
            tenv["OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL"]["value"],
            "rediss://:$(REDIS_PASSWORD)@redis.example.internal:6379/0",
        )
        self.assertNotIn("OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD", tenv)
        self.assertEqual(
            tenv["REDIS_PASSWORD"]["valueFrom"]["secretKeyRef"]["name"],
            "stack-redis-secret",
        )

        # Existing Secret wins over the stack Redis default.
        secret_docs = _load_docs(
            _helm_template(
                *base_args,
                "--set",
                "omega.gateway.authRevocationRedis.existingSecret=django-revocation-redis",
                "--set",
                "omega.gateway.authRevocationRedis.key=revocation-url",
            ).stdout
        )
        sgw = next(
            d
            for d in secret_docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-omega-gateway"
        )
        senv = _env_map(sgw["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(
            senv["OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL"]["valueFrom"][
                "secretKeyRef"
            ],
            {"name": "django-revocation-redis", "key": "revocation-url"},
        )
        self.assertNotIn("REDIS_PASSWORD", senv)

        # Explicit extraEnv override wins over both Secret and stack default.
        override_url = "rediss://revocation.example.com:6380/0"
        override_docs = _load_docs(
            _helm_template(
                *base_args,
                "--set",
                "omega.gateway.authRevocationRedis.existingSecret=django-revocation-redis",
                "--set",
                f"omega.gateway.extraEnv.OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL={override_url}",
            ).stdout
        )
        ogw = next(
            d
            for d in override_docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-omega-gateway"
        )
        oenv = _env_map(ogw["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(
            oenv["OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL"]["value"],
            override_url,
        )
        self.assertNotIn("valueFrom", oenv["OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL"])


if __name__ == "__main__":
    unittest.main()
