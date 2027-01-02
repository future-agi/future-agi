"""Deterministic unit and end-to-end contract tests for load/scale_runner/."""

from __future__ import annotations

import gzip
import io
import json
import os
import pathlib
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from typing import Any, ClassVar
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SCALE_CHECK_DIR = REPO_ROOT / "load" / "scale_check"
for p in (str(REPO_ROOT), str(SCALE_CHECK_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import scale_check
import scale_drain
import scale_inputs

from load.locustfiles import common
from load.scale_runner import drain_config, resources, run_scale, seed_adapter

SAMPLE_ORG_ID = "11111111-1111-4111-8111-111111111111"
SAMPLE_HEAD = "a" * 40


class TestDrainConfig(unittest.TestCase):
    def test_covers_every_infra_key_for_every_journey_with_zero_secrets(self) -> None:
        sets = drain_config.load_finished_sets()
        for journey in common.JOURNEYS:
            cfg = drain_config.build_drain_config(
                journey,
                [SAMPLE_ORG_ID],
                pg_container="scale-pg",
                backend_container="scale-backend",
                kafka_container="scale-kafka",
                simulation_runner_container="scale-sim-runner",
                sets=sets,
            )
            scale_drain.validate_config(cfg)
            drain_config.assert_no_secrets_in_argv(cfg)
            required = set(drain_config.required_infra_for_journey(journey, sets))
            self.assertEqual(set(cfg["infra_commands"]), required, journey)
            self.assertEqual(
                cfg["psql"],
                [
                    "docker",
                    "exec",
                    "scale-pg",
                    "psql",
                    "-U",
                    "futureagi",
                    "-d",
                    "futureagi",
                ],
            )
            # Internal scale stack hides mock-daytona on an internal network; omit
            # daytona_url by default so scale_check.py uses docker exec via infra_commands.
            self.assertNotIn("daytona_url", cfg)

    def test_drain_config_optional_daytona_url_emits_only_when_requested(self) -> None:
        cfg = drain_config.build_drain_config(
            "j1",
            [SAMPLE_ORG_ID],
            pg_container="scale-pg",
            backend_container="scale-backend",
            kafka_container="scale-kafka",
            emit_daytona_url=True,
        )
        self.assertEqual(cfg["daytona_url"], "http://mock-daytona:8080")

    def test_rejects_secret_arguments_in_argv(self) -> None:
        bad = {
            "psql": ["docker", "exec", "-e", "PGPASSWORD=bad", "pg", "psql"],
            "infra_commands": {},
        }
        with self.assertRaises(ValueError):
            drain_config.assert_no_secrets_in_argv(bad)

    def test_all_python_infra_scripts_compile_and_reject_bad_kafka_ident(self) -> None:
        for journey in common.JOURNEYS:
            cfg = drain_config.build_drain_config(
                journey,
                [SAMPLE_ORG_ID],
                pg_container="scale-pg",
                backend_container="scale-backend",
                kafka_container="scale-kafka",
            )
            for name, argv in cfg["infra_commands"].items():
                if "python3" in argv and "-c" in argv:
                    script = argv[argv.index("-c") + 1]
                    compile(script, f"<infra:{name}>", "exec")
        with self.assertRaises(ValueError):
            drain_config.build_drain_config(
                "j4",
                [SAMPLE_ORG_ID],
                pg_container="scale-pg",
                backend_container="scale-backend",
                kafka_container="scale-kafka",
                observed_attrs_kafka_group="bad;rm -rf /",
            )
        for bad_kw in (
            {"pg_container": "-evil"},
            {"backend_container": "--privileged"},
            {"kafka_container": "-bad"},
            {"pg_user": "-U"},
            {"pg_db": "-d"},
            {"temporal_address": "1.1.1.1:7233"},
            {"kafka_bootstrap": "metadata.google.internal:9092"},
        ):
            kwargs = {
                "pg_container": "scale-pg",
                "backend_container": "scale-backend",
                "kafka_container": "scale-kafka",
                **bad_kw,
            }
            with self.assertRaises(ValueError, msg=str(bad_kw)):
                drain_config.build_drain_config("j4", [SAMPLE_ORG_ID], **kwargs)

    def test_mock_daytona_script_rejects_bool_and_negative_and_kafka_lag_rejects_dash(
        self,
    ) -> None:
        script = drain_config._mock_daytona_sandboxes_script("http://mock-daytona:8080")
        self.assertIn("not isinstance(body.get('count'), bool)", script)
        self.assertIn("body['count'] >= 0", script)
        for bad_json in ('{"count": true}', '{"count": -1}'):
            wrapper = (
                "import io, urllib.request\n"
                "class _R(io.BytesIO):\n"
                "    def __enter__(self): return self\n"
                "    def __exit__(self, *a): pass\n"
                f"urllib.request.urlopen = lambda *_a, **_k: _R({bad_json.encode()!r})\n"
                + script
            )
            proc = subprocess.run(
                [sys.executable, "-c", wrapper],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0, bad_json)

        kafka_sh = drain_config._kafka_lag_shell(
            "property-catalog-kafka:9092",
            "futureagi.observed-attributes.consumer.v1",
            "futureagi.observed-attributes.v1",
        )
        awk_part = kafka_sh.split("awk ", 1)[1]
        proc_dash = subprocess.run(
            [
                "sh",
                "-c",
                f"printf 'g futureagi.observed-attributes.v1 0 - - -\\n' | awk {awk_part}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc_dash.returncode, 0)
        proc_num = subprocess.run(
            [
                "sh",
                "-c",
                f"printf 'g futureagi.observed-attributes.v1 0 10 10 3\\n' | awk {awk_part}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_num.returncode, 0)
        self.assertEqual(proc_num.stdout.strip(), "3")

    def test_drain_config_accepted_by_scale_check_drain_for_all_journeys(self) -> None:
        for journey in common.JOURNEYS:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = pathlib.Path(tmp)
                cfg = drain_config.build_drain_config(
                    journey,
                    [SAMPLE_ORG_ID],
                    pg_container="scale-pg",
                    backend_container="scale-backend",
                    kafka_container="scale-kafka",
                )
                cfg_path = tmp_dir / "drain-config.json"
                out_path = tmp_dir / "drain.json"
                cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

                def fake_runner(argv: list[str]) -> str:
                    # Work terminal queries return 10 so work.submitted > 0; checks & infra return 0.
                    joined = " ".join(argv)
                    if "/* work.terminal." in joined:
                        return "10\n"
                    return "0\n"

                def fail_if_host_opener_called(url: str) -> str:
                    raise AssertionError(
                        f"scale_check drain must not call host opener for internal mock-daytona: {url}"
                    )

                rc = scale_check.main(
                    [
                        "drain",
                        "--journey",
                        journey,
                        "--config",
                        str(cfg_path),
                        "--out",
                        str(out_path),
                    ],
                    runner=fake_runner,
                    opener=fail_if_host_opener_called,
                    clock=lambda: 100.0,
                    sleep=lambda _s: None,
                )
                self.assertEqual(rc, 0, journey)
                drain_doc = json.loads(out_path.read_text(encoding="utf-8"))
                scale_inputs.validate_drain(drain_doc)
                self.assertEqual(drain_doc["in_flight"], 0)
                self.assertFalse(drain_doc["details"]["timed_out"])


class TestResourceSamplerMath(unittest.TestCase):
    def test_parsers_and_hold_core_pinning_streak(self) -> None:
        self.assertEqual(resources.parse_vmstat_oom_kill("pgpgin 1\noom_kill 2\n"), 2)
        self.assertEqual(resources.parse_vmstat_oom_kill("pgpgin 1\n"), 0)

        total, used = resources.parse_meminfo(
            "MemTotal:       33554432 kB\nMemAvailable:   16777216 kB\n"
        )
        self.assertEqual(total, 32 * 1024**3)
        self.assertEqual(used, 16 * 1024**3)

        self.assertEqual(resources.parse_cgroup_memory_events("low 0\noom_kill 1\n"), 1)
        self.assertEqual(resources.parse_cgroup_memory_bytes("1073741824\n"), 1024**3)
        self.assertEqual(resources.parse_pg_stat_activity("42,17\n"), (42, 17))
        self.assertEqual(
            resources.count_pool_wait_timeouts(
                "ok\nquery_wait_timeout\npool_wait_timeout\n"
            ),
            2,
        )

        inspect_json = json.dumps(
            [
                {
                    "Id": "abc123456789",
                    "Name": "/proj-clickhouse-1",
                    "Config": {"Labels": {"com.docker.compose.service": "clickhouse"}},
                    "State": {"OOMKilled": False, "Pid": 1234},
                    "RestartCount": 0,
                    "HostConfig": {"Memory": 3 * 1024**3},
                }
            ]
        )
        parsed = resources.parse_docker_inspect_containers(inspect_json)
        self.assertEqual(parsed[0]["name"], "clickhouse")
        self.assertEqual(parsed[0]["memory_limit_bytes"], 3 * 1024**3)

        tracker = resources.ResourceTracker(
            baseline_host_oom_kill=5,
            host_ram_total_bytes=32 * 1024**3,
        )
        # Pinning BEFORE hold must not count toward hold streak.
        tracker.record_sample(
            timestamp=0.0,
            cpu_jiffies={c: (1000, 900) for c in range(6)},
            in_hold=False,
        )
        tracker.record_sample(
            timestamp=10.0,
            cpu_jiffies={c: (2000, 1890) for c in range(6)},
            in_hold=False,
        )
        self.assertEqual(tracker.max_pin_streak_seconds, 0.0)

        # Pinning >= 95% during hold accumulates continuous streak.
        tracker.record_sample(
            timestamp=12.0,
            cpu_jiffies={c: (3000, 2870) for c in range(6)},  # 98% over 2s
            in_hold=True,
        )
        tracker.record_sample(
            timestamp=14.0,
            cpu_jiffies={c: (4000, 3840) for c in range(6)},  # 97% over 2s
            in_hold=True,
        )
        # Drop below 95% resets current streak, keeping max=4.0.
        tracker.record_sample(
            timestamp=16.0,
            cpu_jiffies={c: (5000, 4340) for c in range(6)},  # 50%
            in_hold=True,
            containers=[
                resources.ContainerSample(name="backend", memory_peak_bytes=1024**3),
                resources.ContainerSample(
                    name="clickhouse",
                    memory_peak_bytes=1024**3,
                    memory_limit_bytes=3 * 1024**3,
                ),
            ],
            host_oom_kill=5,
            host_ram_used_bytes=12 * 1024**3,
            pg_total_connections=80,
            pg_active_plus_idle_in_tx=25,
            clickhouse_pool_wait_timeouts=0,
        )
        doc = tracker.to_resources_dict()
        scale_inputs.validate_resources(doc)
        self.assertEqual(
            doc["stack_cores"]["max_seconds_at_or_above_95_pct_during_hold"], 4.0
        )
        self.assertEqual(doc["host"]["oom_kill_delta"], 0)
        self.assertEqual(doc["postgres"]["total_connections_peak"], 80)

    def test_resource_sampler_sample_once_against_fake_proc_and_docker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = pathlib.Path(tmp) / "proc"
            proc_root.mkdir()
            (proc_root / "vmstat").write_text("oom_kill 3\n", encoding="utf-8")
            (proc_root / "meminfo").write_text(
                "MemTotal:       33554432 kB\nMemAvailable:   25165824 kB\n",
                encoding="utf-8",
            )
            (proc_root / "stat").write_text(
                "\n".join(f"cpu{i} 100 0 100 800 0 0 0 0" for i in range(6)) + "\n",
                encoding="utf-8",
            )

            inspect_payload = json.dumps(
                [
                    {
                        "Id": "cid1",
                        "Name": "/proj-backend-1",
                        "Config": {"Labels": {"com.docker.compose.service": "backend"}},
                        "State": {"OOMKilled": False, "Pid": 0},
                        "RestartCount": 0,
                        "HostConfig": {"Memory": 2 * 1024**3},
                    },
                    {
                        "Id": "cid2",
                        "Name": "/proj-clickhouse-1",
                        "Config": {
                            "Labels": {"com.docker.compose.service": "clickhouse"}
                        },
                        "State": {"OOMKilled": False, "Pid": 0},
                        "RestartCount": 0,
                        "HostConfig": {"Memory": 3 * 1024**3},
                    },
                ]
            )

            seen_cmds: list[list[str]] = []

            def fake_cmd(argv: list[str], _timeout: float) -> tuple[int, str]:
                seen_cmds.append(list(argv))
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid1\ncid2\n"
                if argv[:2] == ["docker", "inspect"]:
                    return 0, inspect_payload
                if "psql" in argv:
                    return 0, "33,7\n"
                if argv[:2] == ["docker", "logs"]:
                    if argv[-1] == "proj-pgbouncer":
                        return 0, "query_wait_timeout on pool\n"
                    return 0, "all healthy\n"
                return 0, ""

            sampler = resources.ResourceSampler(
                compose_project="proj",
                pg_container="proj-pg",
                backend_container="proj-backend",
                pgbouncer_container="proj-pgbouncer",
                runner=fake_cmd,
                proc_root=proc_root,
                clock=lambda: 10.0,
            )
            sampler.sample_once()
            doc = sampler.stop()
            scale_inputs.validate_resources(doc)
            self.assertEqual(doc["postgres"]["total_connections_peak"], 33)
            self.assertEqual(doc["postgres"]["active_plus_idle_in_tx_peak"], 7)
            self.assertEqual(doc["clickhouse"]["pool_wait_timeouts"], 1)
            self.assertEqual(doc["host"]["oom_kill_delta"], 0)
            log_cmds = [c for c in seen_cmds if c[:2] == ["docker", "logs"]]
            self.assertEqual(len(log_cmds), 2)
            for cmd in log_cmds:
                self.assertIn("--since", cmd)
                self.assertNotIn("--tail", cmd)
                self.assertIn("--", cmd)
            inspect_cmds = [c for c in seen_cmds if c[:2] == ["docker", "inspect"]]
            self.assertTrue(all("--" in c for c in inspect_cmds))

    def test_resource_sampler_loop_survives_sample_error_and_skip_final_sample(
        self,
    ) -> None:
        import threading

        calls = [0]
        second_call = threading.Event()
        sampler_box: list[resources.ResourceSampler] = []

        def flaky_cmd(argv: list[str], _timeout: float) -> tuple[int, str]:
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("transient docker error")
            if calls[0] == 2:
                sampler_box[0].interval_seconds = 60.0
                second_call.set()
            return 0, ""

        with tempfile.TemporaryDirectory() as tmp:
            sampler = resources.ResourceSampler(
                compose_project="proj",
                pg_container="",
                interval_seconds=0.2,
                runner=flaky_cmd,
                proc_root=pathlib.Path(tmp),
                clock=lambda: 1.0,
            )
            sampler_box.append(sampler)
            sampler.start()
            self.assertTrue(second_call.wait(timeout=3.0))
            self.assertEqual(calls[0], 2)
            doc = sampler.stop(final_sample=False)
            self.assertEqual(calls[0], 2)
            scale_inputs.validate_resources(doc)

    def test_resource_sampler_fails_when_reads_drop_out_during_hold(self) -> None:
        inspect_payload = json.dumps(
            [
                {
                    "Id": "cid1",
                    "Name": "/proj-backend-1",
                    "Config": {"Labels": {"com.docker.compose.service": "backend"}},
                    "State": {"OOMKilled": False, "Pid": 0},
                    "RestartCount": 0,
                    "HostConfig": {"Memory": 2 * 1024**3},
                }
            ]
        )

        def _make_proc(tmp_path: pathlib.Path) -> pathlib.Path:
            proc_root = tmp_path / "proc"
            proc_root.mkdir(exist_ok=True)
            (proc_root / "vmstat").write_text("oom_kill 1\n", encoding="utf-8")
            (proc_root / "meminfo").write_text(
                "MemTotal:       33554432 kB\nMemAvailable:   25165824 kB\n",
                encoding="utf-8",
            )
            (proc_root / "stat").write_text(
                "\n".join(f"cpu{i} 100 0 100 800 0 0 0 0" for i in range(6)) + "\n",
                encoding="utf-8",
            )
            return proc_root

        # Case 1: docker inspect works once before hold, then fails 13 straight times (through hold + final).
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = _make_proc(pathlib.Path(tmp))
            inspect_calls = [0]

            def docker_drops_after_first(
                argv: list[str], _timeout: float
            ) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid1\n"
                if argv[:2] == ["docker", "inspect"]:
                    inspect_calls[0] += 1
                    return (0, inspect_payload) if inspect_calls[0] == 1 else (1, "")
                if "psql" in argv:
                    return 0, "10,2\n"
                return 0, ""

            sampler = resources.ResourceSampler(
                compose_project="proj",
                pg_container="proj-pg",
                runner=docker_drops_after_first,
                proc_root=proc_root,
                clock=lambda: 10.0,
                final_read_retry_sleep=0.0,
            )
            sampler.sample_once()  # warmup succeeds
            sampler.set_in_hold(True)
            for _ in range(12):
                sampler.sample_once()  # hold reads fail
            sampler.set_in_hold(False)
            with self.assertRaises(RuntimeError) as caught:
                sampler.stop(final_sample=True)
            self.assertIn("docker container inspect", str(caught.exception))

        # Case 2: docker inspect fails for most of hold, even if final sample recovers.
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = _make_proc(pathlib.Path(tmp))
            inspect_calls = [0]

            def docker_drops_during_hold_recovers_at_end(
                argv: list[str], _timeout: float
            ) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid1\n"
                if argv[:2] == ["docker", "inspect"]:
                    inspect_calls[0] += 1
                    # 1st (warmup), 2nd (first hold), and 12th (final) succeed; 3..11 fail.
                    return (
                        (0, inspect_payload)
                        if inspect_calls[0] in (1, 2, 12)
                        else (1, "")
                    )
                if "psql" in argv:
                    return 0, "10,2\n"
                return 0, ""

            sampler = resources.ResourceSampler(
                compose_project="proj",
                pg_container="proj-pg",
                runner=docker_drops_during_hold_recovers_at_end,
                proc_root=proc_root,
                clock=lambda: 10.0,
            )
            sampler.sample_once()
            sampler.set_in_hold(True)
            for _ in range(10):
                sampler.sample_once()
            sampler.set_in_hold(False)
            with self.assertRaises(RuntimeError) as caught:
                sampler.stop(final_sample=True)
            self.assertIn("docker container inspect", str(caught.exception))

        # Case 3: postgres reads stop after warmup -> fails closed.
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = _make_proc(pathlib.Path(tmp))
            pg_calls = [0]

            def pg_drops(argv: list[str], _timeout: float) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid1\n"
                if argv[:2] == ["docker", "inspect"]:
                    return 0, inspect_payload
                if "psql" in argv:
                    pg_calls[0] += 1
                    return (0, "10,2\n") if pg_calls[0] == 1 else (1, "")
                return 0, ""

            sampler = resources.ResourceSampler(
                compose_project="proj",
                pg_container="proj-pg",
                runner=pg_drops,
                proc_root=proc_root,
                clock=lambda: 10.0,
                final_read_retry_sleep=0.0,
            )
            sampler.sample_once()
            sampler.set_in_hold(True)
            for _ in range(5):
                sampler.sample_once()
            sampler.set_in_hold(False)
            with self.assertRaises(RuntimeError) as caught:
                sampler.stop(final_sample=True)
            self.assertIn("postgres pg_stat_activity", str(caught.exception))

        # Case 4: losing even a single host /proc file (stat) during hold fails closed.
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = _make_proc(pathlib.Path(tmp))

            def healthy_docker(argv: list[str], _timeout: float) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid1\n"
                if argv[:2] == ["docker", "inspect"]:
                    return 0, inspect_payload
                if "psql" in argv:
                    return 0, "10,2\n"
                return 0, ""

            sampler = resources.ResourceSampler(
                compose_project="proj",
                pg_container="proj-pg",
                runner=healthy_docker,
                proc_root=proc_root,
                clock=lambda: 10.0,
                final_read_retry_sleep=0.0,
            )
            sampler.sample_once()
            (proc_root / "stat").unlink()
            sampler.set_in_hold(True)
            for _ in range(5):
                sampler.sample_once()
            sampler.set_in_hold(False)
            with self.assertRaises(RuntimeError) as caught:
                sampler.stop(final_sample=True)
            self.assertIn("host /proc metrics", str(caught.exception))

        # Case 5: background loop wakes promptly on set_in_hold(True) and stop().
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = _make_proc(pathlib.Path(tmp))
            initial_sampled = threading.Event()
            hold_sampled = threading.Event()
            sampler_ref: list[resources.ResourceSampler] = []

            def wake_docker(argv: list[str], _timeout: float) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid1\n"
                if argv[:2] == ["docker", "inspect"]:
                    return 0, inspect_payload
                if "psql" in argv:
                    return 0, "10,2\n"
                return 0, ""

            def wake_clock() -> float:
                if sampler_ref:
                    s = sampler_ref[0]
                    if s.container_reads_ok >= 1:
                        initial_sampled.set()
                    if s.hold_container_reads_ok >= 1:
                        hold_sampled.set()
                return 10.0

            sampler = resources.ResourceSampler(
                compose_project="proj",
                pg_container="proj-pg",
                interval_seconds=60.0,
                runner=wake_docker,
                proc_root=proc_root,
                clock=wake_clock,
            )
            sampler_ref.append(sampler)
            stopped = False
            sampler.start()
            try:
                self.assertTrue(
                    initial_sampled.wait(timeout=3.0),
                    "initial background sample must complete before hold starts",
                )
                sampler.set_in_hold(True)
                self.assertTrue(
                    hold_sampled.wait(timeout=3.0),
                    "set_in_hold(True) must wake background sampler loop promptly",
                )
                sampler.set_in_hold(False)
                doc = sampler.stop(final_sample=True)
                stopped = True
            finally:
                if not stopped:
                    sampler.stop(final_sample=False, require_reads=False)
            scale_inputs.validate_resources(doc)
            self.assertGreaterEqual(sampler.hold_container_reads_ok, 1)
            self.assertGreaterEqual(sampler.hold_pg_reads_ok, 1)
            self.assertGreaterEqual(sampler.hold_host_reads_ok, 1)

        # Case 6: healthy hold tolerating 1 transient blip (9/10 = 90% in hold + final ok) passes.
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = _make_proc(pathlib.Path(tmp))
            inspect_calls = [0]

            def single_transient_blip(
                argv: list[str], _timeout: float
            ) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid1\n"
                if argv[:2] == ["docker", "inspect"]:
                    inspect_calls[0] += 1
                    return (1, "") if inspect_calls[0] == 4 else (0, inspect_payload)
                if "psql" in argv:
                    return 0, "10,2\n"
                return 0, ""

            sampler = resources.ResourceSampler(
                compose_project="proj",
                pg_container="proj-pg",
                runner=single_transient_blip,
                proc_root=proc_root,
                clock=lambda: 10.0,
            )
            sampler.sample_once()
            sampler.set_in_hold(True)
            for _ in range(10):
                sampler.sample_once()
            sampler.set_in_hold(False)
            doc = sampler.stop(final_sample=True)
            scale_inputs.validate_resources(doc)

    def test_final_read_retries_up_to_three_times_and_keeps_early_stop_failure(
        self,
    ) -> None:
        inspect_payload = json.dumps(
            [
                {
                    "Id": "cid1",
                    "Name": "/proj-backend-1",
                    "Config": {"Labels": {"com.docker.compose.service": "backend"}},
                    "State": {"OOMKilled": False, "Pid": 0},
                    "RestartCount": 0,
                    "HostConfig": {"Memory": 2 * 1024**3},
                }
            ]
        )

        def _make_proc(tmp_path: pathlib.Path) -> pathlib.Path:
            proc_root = tmp_path / "proc"
            proc_root.mkdir(exist_ok=True)
            (proc_root / "vmstat").write_text("oom_kill 1\n", encoding="utf-8")
            (proc_root / "meminfo").write_text(
                "MemTotal:       33554432 kB\nMemAvailable:   25165824 kB\n",
                encoding="utf-8",
            )
            (proc_root / "stat").write_text(
                "\n".join(f"cpu{i} 100 0 100 800 0 0 0 0" for i in range(6)) + "\n",
                encoding="utf-8",
            )
            return proc_root

        # Case A: 13 good reads, first final read fails (14th), retry 1 (15th) succeeds -> PASS.
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = _make_proc(pathlib.Path(tmp))
            inspect_calls = [0]
            sleeps: list[float] = []

            def fail_14th_only(argv: list[str], _timeout: float) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid1\n"
                if argv[:2] == ["docker", "inspect"]:
                    inspect_calls[0] += 1
                    return (1, "") if inspect_calls[0] == 14 else (0, inspect_payload)
                if "psql" in argv:
                    return 0, "10,2\n"
                return 0, ""

            sampler = resources.ResourceSampler(
                compose_project="proj",
                pg_container="proj-pg",
                runner=fail_14th_only,
                proc_root=proc_root,
                clock=lambda: 10.0,
            )
            sampler.sample_once()
            sampler.set_in_hold(True)
            for _ in range(12):
                sampler.sample_once()
            sampler.set_in_hold(False)
            with mock.patch.object(resources.time, "sleep", side_effect=sleeps.append):
                doc = sampler.stop(final_sample=True)
            scale_inputs.validate_resources(doc)
            self.assertEqual(sleeps, [1.0])
            self.assertEqual(inspect_calls[0], 15)
            self.assertEqual(sampler.container_reads_ok, 14)
            self.assertEqual(sampler.container_reads_failed, 0)

        # Case B: short run (5 prior reads), final read fails 3 times and succeeds on 3rd retry (4th final attempt).
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = _make_proc(pathlib.Path(tmp))
            inspect_calls = [0]
            sleeps = []

            def succeed_on_third_retry(
                argv: list[str], _timeout: float
            ) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid1\n"
                if argv[:2] == ["docker", "inspect"]:
                    inspect_calls[0] += 1
                    return (
                        (1, "")
                        if inspect_calls[0] in (6, 7, 8)
                        else (0, inspect_payload)
                    )
                if "psql" in argv:
                    return 0, "10,2\n"
                return 0, ""

            sampler = resources.ResourceSampler(
                compose_project="proj",
                pg_container="proj-pg",
                runner=succeed_on_third_retry,
                proc_root=proc_root,
                clock=lambda: 10.0,
            )
            sampler.sample_once()
            sampler.set_in_hold(True)
            for _ in range(4):
                sampler.sample_once()
            sampler.set_in_hold(False)
            with mock.patch.object(resources.time, "sleep", side_effect=sleeps.append):
                doc = sampler.stop(final_sample=True)
            scale_inputs.validate_resources(doc)
            self.assertEqual(sleeps, [1.0, 1.0, 1.0])
            self.assertEqual(inspect_calls[0], 9)
            self.assertEqual(sampler.container_reads_ok, 6)
            self.assertEqual(sampler.container_reads_failed, 0)

        # Case C: final read fails all 4 attempts (initial + 3 retries) -> raises with partial resources attached.
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = _make_proc(pathlib.Path(tmp))
            inspect_calls = [0]
            sleeps = []

            def fail_all_final(argv: list[str], _timeout: float) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid1\n"
                if argv[:2] == ["docker", "inspect"]:
                    inspect_calls[0] += 1
                    return (0, inspect_payload) if inspect_calls[0] <= 13 else (1, "")
                if "psql" in argv:
                    return 0, "10,2\n"
                return 0, ""

            sampler = resources.ResourceSampler(
                compose_project="proj",
                pg_container="proj-pg",
                runner=fail_all_final,
                proc_root=proc_root,
                clock=lambda: 10.0,
            )
            sampler.sample_once()
            sampler.set_in_hold(True)
            for _ in range(12):
                sampler.sample_once()
            sampler.set_in_hold(False)
            with (
                mock.patch.object(resources.time, "sleep", side_effect=sleeps.append),
                self.assertRaises(RuntimeError) as caught,
            ):
                sampler.stop(final_sample=True)
            self.assertIn("final sample failed", str(caught.exception))
            self.assertEqual(sleeps, [1.0, 1.0, 1.0])
            self.assertEqual(inspect_calls[0], 17)
            attached = getattr(caught.exception, "resources", None)
            self.assertIsInstance(attached, dict)
            scale_inputs.validate_resources(attached)

        # Case D: readings stop during hold, final read succeeds -> still fails and attaches partial resources.
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = _make_proc(pathlib.Path(tmp))
            inspect_calls = [0]
            sleeps = []

            def stop_during_hold(argv: list[str], _timeout: float) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid1\n"
                if argv[:2] == ["docker", "inspect"]:
                    inspect_calls[0] += 1
                    return (
                        (0, inspect_payload) if inspect_calls[0] in (1, 12) else (1, "")
                    )
                if "psql" in argv:
                    return 0, "10,2\n"
                return 0, ""

            sampler = resources.ResourceSampler(
                compose_project="proj",
                pg_container="proj-pg",
                runner=stop_during_hold,
                proc_root=proc_root,
                clock=lambda: 10.0,
            )
            sampler.sample_once()
            sampler.set_in_hold(True)
            for _ in range(10):
                sampler.sample_once()
            sampler.set_in_hold(False)
            with (
                mock.patch.object(resources.time, "sleep", side_effect=sleeps.append),
                self.assertRaises(RuntimeError) as caught,
            ):
                sampler.stop(final_sample=True)
            self.assertIn("no successful reads during hold", str(caught.exception))
            self.assertEqual(sleeps, [])
            attached = getattr(caught.exception, "resources", None)
            self.assertIsInstance(attached, dict)
            scale_inputs.validate_resources(attached)

        # Case E: require_reads=False does not sleep/retry when final read fails.
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = _make_proc(pathlib.Path(tmp))
            inspect_calls = [0]
            sleeps = []

            def fail_final_optional(
                argv: list[str], _timeout: float
            ) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid1\n"
                if argv[:2] == ["docker", "inspect"]:
                    inspect_calls[0] += 1
                    return (0, inspect_payload) if inspect_calls[0] == 1 else (1, "")
                if "psql" in argv:
                    return 0, "10,2\n"
                return 0, ""

            sampler = resources.ResourceSampler(
                compose_project="proj",
                pg_container="proj-pg",
                runner=fail_final_optional,
                proc_root=proc_root,
                clock=lambda: 10.0,
            )
            sampler.sample_once()
            with mock.patch.object(resources.time, "sleep", side_effect=sleeps.append):
                doc = sampler.stop(final_sample=True, require_reads=False)
            self.assertEqual(sleeps, [])
            self.assertEqual(inspect_calls[0], 2)
            scale_inputs.validate_resources(doc)


class TestSeedAdapterHelpers(unittest.TestCase):
    def test_deterministic_tar_gz_and_minio_key_and_storage_state(self) -> None:
        a = seed_adapter.deterministic_source_archive_bytes(0, 42)
        b = seed_adapter.deterministic_source_archive_bytes(0, 42)
        self.assertEqual(a, b)
        with (
            gzip.GzipFile(fileobj=io.BytesIO(a)) as gz,
            tarfile.open(fileobj=gz, mode="r:") as tar,
        ):
            names = tar.getnames()
        self.assertEqual(names, ["source/main.py", "source/requirements.txt"])
        self.assertEqual(
            seed_adapter.source_object_key(SAMPLE_ORG_ID, "src-1"),
            f"harness-sources/{SAMPLE_ORG_ID}/src-1.tar.gz",
        )
        state = seed_adapter.build_browser_storage_state(
            "http://frontend:3000/",
            {"access_token": "acc-1", "refresh_token": "ref-1"},
        )
        self.assertEqual(state["origins"][0]["origin"], "http://frontend:3000")
        ls = {
            item["name"]: item["value"] for item in state["origins"][0]["localStorage"]
        }
        self.assertEqual(ls["accessToken"], "acc-1")
        self.assertEqual(ls["refreshToken"], "ref-1")
        email = seed_adapter.synthetic_org_email(0, 42)
        self.assertTrue(email.startswith("e2e-licensed-"))
        self.assertTrue(email.endswith(f"@{seed_adapter.SCALE_EMAIL_DOMAIN}"))


class _StubSampler:
    instances: ClassVar[list[_StubSampler]] = []

    def __init__(self, **_kwargs: Any) -> None:
        self.started = False
        self.stopped = False
        self.stop_final_sample: bool | None = None
        self.hold_events: list[bool] = []
        self.on_stop_cb: Any = None
        _StubSampler.instances.append(self)

    def start(self) -> None:
        self.started = True

    def set_in_hold(self, active: bool) -> None:
        self.hold_events.append(active)

    def stop(self, *, final_sample: bool = True) -> dict[str, Any]:
        self.stopped = True
        self.stop_final_sample = final_sample
        if self.on_stop_cb is not None:
            self.on_stop_cb()
        return {
            "schema": "scale-resources/1",
            "containers": [
                {
                    "name": "backend",
                    "oom_killed": False,
                    "restart_count": 0,
                    "cgroup_oom_kill": 0,
                    "memory_peak_bytes": 1024**3,
                },
                {
                    "name": "clickhouse",
                    "oom_killed": False,
                    "restart_count": 0,
                    "cgroup_oom_kill": 0,
                    "memory_peak_bytes": 1024**3,
                },
            ],
            "host": {
                "oom_kill_delta": 0,
                "ram_peak_bytes": 12 * 1024**3,
                "ram_total_bytes": 32 * 1024**3,
            },
            "postgres": {
                "total_connections_peak": 50,
                "active_plus_idle_in_tx_peak": 20,
            },
            "clickhouse": {
                "memory_peak_bytes": 1024**3,
                "memory_limit_bytes": 3 * 1024**3,
                "pool_wait_timeouts": 0,
            },
            "stack_cores": {"max_seconds_at_or_above_95_pct_during_hold": 0.0},
        }


class TestScaleRunnerLifecycle(unittest.TestCase):
    def _make_fake_repo(self, base: pathlib.Path) -> pathlib.Path:
        (base / "e2e" / "stack" / "scale").mkdir(parents=True)
        (base / "e2e" / "stack" / "scale" / "preflight.py").write_text(
            "print('ok')\n", encoding="utf-8"
        )
        (base / "e2e" / "stack" / "scale" / "generate_scale_certs.py").write_text(
            "print('certs')\n", encoding="utf-8"
        )
        (base / "load" / "scale_runner").mkdir(parents=True)
        (base / "load" / "scale_runner" / "seed_adapter.py").write_text(
            "print('seed')\n", encoding="utf-8"
        )
        (base / "load" / "scale_check").mkdir(parents=True)
        (base / "load" / "scale_check" / "scale_check.py").write_text(
            "print('drain')\n", encoding="utf-8"
        )
        return base

    def test_refuses_when_e2e_put_lock_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            lock_file = tmp_dir / "E2E-PUT-IN-PROGRESS"
            lock_file.write_text("busy\n", encoding="utf-8")
            calls: list[list[str]] = []

            cfg = run_scale.RunnerConfig(
                journey="j1",
                head=SAMPLE_HEAD,
                out_dir=tmp_dir / "out",
                put_lock_file=lock_file,
                lock_file=tmp_dir / "runner.lock",
                repo_root=self._make_fake_repo(tmp_dir / "repo"),
            )
            runner = run_scale.ScaleRunner(
                cfg,
                exec_fn=lambda argv, **_kw: (
                    calls.append(list(argv)) or run_scale.CmdResult(0)
                ),
                sampler_factory=_StubSampler,
                install_signals=False,
            )
            self.assertEqual(runner.run(), 3)
            self.assertEqual(calls, [])

    def test_refuses_unsafe_target_url_before_touching_docker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            calls: list[list[str]] = []
            cfg = run_scale.RunnerConfig(
                journey="j1",
                head=SAMPLE_HEAD,
                out_dir=tmp_dir / "out",
                put_lock_file=tmp_dir / "missing-lock",
                lock_file=tmp_dir / "runner.lock",
                target_url="https://app.futureagi.com",
                repo_root=self._make_fake_repo(tmp_dir / "repo"),
            )
            runner = run_scale.ScaleRunner(
                cfg,
                exec_fn=lambda argv, **_kw: (
                    calls.append(list(argv)) or run_scale.CmdResult(0)
                ),
                sampler_factory=_StubSampler,
                install_signals=False,
            )
            self.assertEqual(runner.run(), 3)
            self.assertEqual(calls, [])

    def test_audit_env_keys_blocks_unapproved_secrets(self) -> None:
        self.assertEqual(
            run_scale.audit_env_keys(
                [
                    "AGENTCC_INTERNAL_API_KEY=x",
                    "AGENTCC_WEBHOOK_SECRET=x",
                    "AGENTCC_CONTROL_PLANE_TOKEN=x",
                    "AGENTCC_MCP_DJANGO_SECRET=x",
                    "ANTHROPIC_API_KEY=",
                    "AWS_ACCESS_KEY_ID=",
                    "GOOGLE_APPLICATION_CREDENTIALS=",
                    "OPENAI_API_KEY=sk-live-blocked",
                    "AWS_SECRET_ACCESS_KEY=x",
                    "E2B_API_KEY=x",
                    "GOOGLE_APPLICATION_CREDENTIALS=/app/Vertex_AI_Creds.json",
                ]
            ),
            [
                "AWS_SECRET_ACCESS_KEY",
                "E2B_API_KEY",
                "GOOGLE_APPLICATION_CREDENTIALS",
                "OPENAI_API_KEY",
            ],
        )

    def _run_with_drain_behavior(
        self,
        *,
        drain_rc: int = 0,
        drain_payload: dict[str, Any] | None = None,
        preempt_during_locust: bool = False,
        intentional_failures: int = 0,
        omit_load_json: bool = False,
    ) -> tuple[int, list[list[str]], pathlib.Path, dict[str, Any]]:
        tmp_obj = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_obj.cleanup)
        tmp_dir = pathlib.Path(tmp_obj.name)
        repo = self._make_fake_repo(tmp_dir / "repo")
        out_dir = tmp_dir / "out"
        calls: list[list[str]] = []
        _StubSampler.instances.clear()

        cfg = run_scale.RunnerConfig(
            journey="j1",
            head=SAMPLE_HEAD,
            out_dir=out_dir,
            run_id="j1-test-run",
            put_lock_file=tmp_dir / "missing-lock",
            lock_file=tmp_dir / "runner.lock",
            skip_probes=True,
            repo_root=repo,
        )

        runner_box: list[run_scale.ScaleRunner] = []
        up_called = [False]

        def fake_exec(argv: list[str], **_kw: Any) -> run_scale.CmdResult:
            calls.append(list(argv))
            cmd = list(argv)
            if "up" in cmd and "--wait" in cmd:
                up_called[0] = True
                return run_scale.CmdResult(0)
            if cmd[:2] == ["docker", "ps"] and "-q" in cmd:
                return run_scale.CmdResult(
                    0, "cid-backend\ncid-clickhouse\n" if up_called[0] else ""
                )
            if "compose" in cmd and "ps" in cmd and "-q" in cmd:
                service = cmd[-1]
                return run_scale.CmdResult(0, f"cid-{service}\n")
            if cmd[:3] == ["docker", "image", "inspect"]:
                return run_scale.CmdResult(0, f"sha256:img-{cmd[-1]}\n")
            if cmd[:2] == ["docker", "inspect"]:
                if "--format" in cmd and "{{json .Config.Env}}" in cmd:
                    return run_scale.CmdResult(
                        0, json.dumps(["AGENTCC_INTERNAL_API_KEY=local"])
                    )
                return run_scale.CmdResult(
                    0, "backend=sha256:backend1\nclickhouse=sha256:ch1\n"
                )
            if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith("seed-manifest.json"):
                manifest = {
                    "org_ids": [SAMPLE_ORG_ID],
                    "orgs": [{"organization_id": SAMPLE_ORG_ID}],
                }
                pathlib.Path(cmd[-1]).write_text(json.dumps(manifest), encoding="utf-8")
                return run_scale.CmdResult(0)
            if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith("storage-state.json"):
                pathlib.Path(cmd[-1]).write_text("{}", encoding="utf-8")
                return run_scale.CmdResult(0)
            if cmd[:2] == ["docker", "run"] and any(
                "j1_sandbox_queuing.py" in a for a in cmd
            ):
                if preempt_during_locust:
                    runner_box[0].preempted.set()
                    raise run_scale.PreemptedError("SIGTERM")
                work_mount = next(
                    cmd[i + 1]
                    for i, tok in enumerate(cmd)
                    if tok == "-v" and cmd[i + 1].endswith(":/work:rw")
                )
                work_host = pathlib.Path(work_mount.rsplit(":/work:rw", 1)[0])
                (work_host / "load-handoff.json").write_text(
                    json.dumps({"intentional_failures": intentional_failures}),
                    encoding="utf-8",
                )
                if not omit_load_json:
                    (out_dir / "load.json").write_text(
                        json.dumps({"schema": "scale-load/1"}), encoding="utf-8"
                    )
                return run_scale.CmdResult(0)
            if len(cmd) >= 3 and cmd[2] == "drain":
                # Sampler must remain active through drain and stop only after drain finishes.
                self.assertFalse(_StubSampler.instances[-1].stopped)
                if drain_rc == 0 and drain_payload is not None:
                    out_idx = cmd.index("--out") + 1
                    pathlib.Path(cmd[out_idx]).write_text(
                        json.dumps(drain_payload), encoding="utf-8"
                    )
                return run_scale.CmdResult(
                    drain_rc, "", "drain err" if drain_rc else ""
                )
            if "ps" in cmd and "-a" in cmd:
                return run_scale.CmdResult(0, "backend Up\n")
            if "logs" in cmd:
                return run_scale.CmdResult(0, "tail logs\n")
            return run_scale.CmdResult(0)

        runner = run_scale.ScaleRunner(
            cfg,
            exec_fn=fake_exec,
            sampler_factory=_StubSampler,
            install_signals=False,
        )
        runner_box.append(runner)
        rc = runner.run()
        run_doc = (
            json.loads((out_dir / "run.json").read_text(encoding="utf-8"))
            if (out_dir / "run.json").is_file()
            else {}
        )
        return rc, calls, out_dir, run_doc

    def test_drain_exit_5_captures_diagnostics_before_teardown_and_propagates_5(
        self,
    ) -> None:
        rc, calls, out_dir, run_doc = self._run_with_drain_behavior(drain_rc=5)
        self.assertEqual(rc, 5)
        scale_inputs.validate_run(run_doc)
        self.assertEqual(run_doc["outcome"], "failed")
        self.assertEqual(run_doc["exit_code"], 5)
        self.assertIn("drain adapter exited 5", run_doc["reason"])
        self.assertTrue((out_dir / "diagnostics" / "compose-ps.txt").is_file())
        self.assertTrue((out_dir / "diagnostics" / "compose-logs-tail.txt").is_file())
        # Diagnostics ps/logs must occur strictly BEFORE compose down.
        logs_idx = next(
            i for i, c in enumerate(calls) if "logs" in c and "--tail=200" in c
        )
        down_idx = next(i for i, c in enumerate(calls) if "down" in c and "-v" in c)
        self.assertLess(logs_idx, down_idx)

    def test_drain_timeout_exits_0_captures_diagnostics_and_writes_run_json(
        self,
    ) -> None:
        drain_payload = {
            "schema": "scale-drain/1",
            "journey": "j1",
            "in_flight": 2,
            "failed_count": 0,
            "reaped_count": 0,
            "total_terminal": 5,
            "drain_seconds": 300.0,
            "details": {"checks": [], "infra": [], "timed_out": True},
        }
        rc, calls, out_dir, run_doc = self._run_with_drain_behavior(
            drain_rc=0, drain_payload=drain_payload, intentional_failures=4
        )
        self.assertEqual(rc, 0)
        scale_inputs.validate_run(run_doc)
        self.assertEqual(run_doc["intentional_failures"], 4)
        self.assertTrue((out_dir / "diagnostics" / "compose-logs-tail.txt").is_file())
        self.assertTrue(any("down" in c and "-v" in c for c in calls))
        # Compose scale-fixture-init owns TLS certs; runner must invoke /srv/scale/preflight.py.
        self.assertFalse(any("generate_scale_certs.py" in " ".join(c) for c in calls))
        self.assertTrue(any("/srv/scale/preflight.py" in c for c in calls))
        self.assertTrue(
            any(
                c[:3] == ["docker", "rm", "-f"] and c[-1].endswith("-preflight")
                for c in calls
            )
        )
        # Sensitive runner scratch artifacts must never persist under out_dir.
        self.assertFalse((out_dir / ".runner").exists())
        self.assertFalse(list(out_dir.rglob("seed-manifest.json")))
        self.assertFalse(list(out_dir.rglob("storage-state.json")))
        self.assertTrue((out_dir / "resources.json").is_file())
        self.assertTrue(_StubSampler.instances[-1].stopped)

    def test_missing_load_json_after_locust_zero_exits_3(self) -> None:
        rc, calls, out_dir, run_doc = self._run_with_drain_behavior(omit_load_json=True)
        self.assertEqual(rc, 3)
        scale_inputs.validate_run(run_doc)
        self.assertEqual(run_doc["outcome"], "failed")
        self.assertEqual(run_doc["exit_code"], 3)
        self.assertIn("load.json", run_doc["reason"])
        self.assertFalse(any(len(c) >= 3 and c[2] == "drain" for c in calls))
        self.assertTrue((out_dir / "diagnostics" / "reason.txt").is_file())

    def test_failed_stop_check_saves_load_and_resources_and_names_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            repo = self._make_fake_repo(tmp_dir / "repo")
            out_dir = tmp_dir / "out"
            up_called = [False]
            _StubSampler.instances.clear()

            cfg = run_scale.RunnerConfig(
                journey="smoke",
                head=SAMPLE_HEAD,
                out_dir=out_dir,
                run_id="smoke-stop-check-fail",
                put_lock_file=tmp_dir / "missing-lock",
                lock_file=tmp_dir / "runner.lock",
                skip_probes=True,
                repo_root=repo,
            )

            def fake_exec(argv: list[str], **_kw: Any) -> run_scale.CmdResult:
                cmd = list(argv)
                if "up" in cmd and "--wait" in cmd:
                    up_called[0] = True
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "ps"] and "-q" in cmd:
                    return run_scale.CmdResult(
                        0, "cid-backend\n" if up_called[0] else ""
                    )
                if "compose" in cmd and "ps" in cmd and "-q" in cmd:
                    return run_scale.CmdResult(0, f"cid-{cmd[-1]}\n")
                if cmd[:3] == ["docker", "image", "inspect"]:
                    return run_scale.CmdResult(0, "sha256:img-1\n")
                if cmd[:2] == ["docker", "inspect"]:
                    if "--format" in cmd and "{{json .Config.Env}}" in cmd:
                        return run_scale.CmdResult(
                            0, json.dumps(["AGENTCC_INTERNAL_API_KEY=local"])
                        )
                    return run_scale.CmdResult(0, "backend=sha256:backend1\n")
                if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                    "seed-manifest.json"
                ):
                    pathlib.Path(cmd[-1]).write_text(
                        json.dumps(
                            {
                                "org_ids": [SAMPLE_ORG_ID],
                                "orgs": [{"organization_id": SAMPLE_ORG_ID}],
                            }
                        ),
                        encoding="utf-8",
                    )
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                    "storage-state.json"
                ):
                    pathlib.Path(cmd[-1]).write_text("{}", encoding="utf-8")
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "run"] and any("smoke.py" in a for a in cmd):
                    work_mount = next(
                        cmd[i + 1]
                        for i, tok in enumerate(cmd)
                        if tok == "-v" and cmd[i + 1].endswith(":/work:rw")
                    )
                    work_host = pathlib.Path(work_mount.rsplit(":/work:rw", 1)[0])
                    (work_host / "load-handoff.json").write_text(
                        json.dumps(
                            {
                                "journey": "smoke",
                                "intentional_failures": 0,
                                "failed_stop_checks": ["smoke_completed_job_required"],
                            }
                        ),
                        encoding="utf-8",
                    )
                    load_payload = {
                        "schema": "scale-load/1",
                        "journey": "smoke",
                        "phases": {
                            "hold": {
                                "requests": [
                                    {
                                        "name": "smoke_harness_environments_list",
                                        "class": "read",
                                        "count": 100,
                                        "p50_ms": 10.0,
                                        "p95_ms": 20.0,
                                        "p99_ms": 25.0,
                                        "failures": {
                                            "unexpected_5xx": 0,
                                            "unexpected_429": 0,
                                            "injected": 0,
                                            "intentional_backpressure": 0,
                                            "other": 0,
                                        },
                                    },
                                    {
                                        "name": "smoke_completed_job_required",
                                        "class": "write",
                                        "count": 1,
                                        "p50_ms": 0.0,
                                        "p95_ms": 0.0,
                                        "p99_ms": 0.0,
                                        "failures": {
                                            "unexpected_5xx": 0,
                                            "unexpected_429": 0,
                                            "injected": 0,
                                            "intentional_backpressure": 0,
                                            "other": 1,
                                        },
                                    },
                                ]
                            }
                        },
                    }
                    (out_dir / "load.json").write_text(
                        json.dumps(load_payload), encoding="utf-8"
                    )
                    return run_scale.CmdResult(
                        1,
                        "",
                        "scale_locust mandatory stop check failed (smoke): smoke_completed_job_required\n"
                        "Authorization: Bearer secret-locust-token-12345\n",
                    )
                if "ps" in cmd and "-a" in cmd:
                    return run_scale.CmdResult(0, "backend Up\n")
                if "logs" in cmd:
                    return run_scale.CmdResult(0, "tail logs\n")
                return run_scale.CmdResult(0)

            stderr_buf = io.StringIO()
            runner = run_scale.ScaleRunner(
                cfg,
                exec_fn=fake_exec,
                sampler_factory=_StubSampler,
                install_signals=False,
            )
            with mock.patch("sys.stderr", stderr_buf):
                rc = runner.run()

            self.assertEqual(rc, 3)
            self.assertTrue((out_dir / "run.json").is_file())
            failed_run_doc = json.loads(
                (out_dir / "run.json").read_text(encoding="utf-8")
            )
            scale_inputs.validate_run(failed_run_doc)
            self.assertEqual(failed_run_doc["outcome"], "failed")
            self.assertEqual(failed_run_doc["exit_code"], 3)
            self.assertIn("smoke_completed_job_required", failed_run_doc["reason"])
            self.assertNotIn("secret-locust-token-12345", failed_run_doc["reason"])
            self.assertTrue((out_dir / "load.json").is_file())
            scale_inputs.validate_load(
                json.loads((out_dir / "load.json").read_text(encoding="utf-8"))
            )
            self.assertTrue((out_dir / "resources.json").is_file())
            scale_inputs.validate_resources(
                json.loads((out_dir / "resources.json").read_text(encoding="utf-8"))
            )
            self.assertEqual(scale_check.main(["check", str(out_dir)]), 1)
            reason = (out_dir / "diagnostics" / "reason.txt").read_text(
                encoding="utf-8"
            )
            self.assertIn("smoke_completed_job_required", reason)
            self.assertIn("smoke_completed_job_required", stderr_buf.getvalue())
            locust_err = (out_dir / "diagnostics" / "locust-stderr.txt").read_text(
                encoding="utf-8"
            )
            self.assertIn("smoke_completed_job_required", locust_err)
            self.assertNotIn("secret-locust-token-12345", locust_err)

        # Fallback stderr parsing when load-handoff.json is absent.
        with tempfile.TemporaryDirectory() as tmp:
            missing_handoff = pathlib.Path(tmp) / "missing-handoff.json"
            parsed_checks = run_scale._read_failed_stop_checks(
                missing_handoff,
                "scale_locust mandatory stop check failed (j7): j7_ready_episode_required\n",
            )
            self.assertEqual(parsed_checks, ["j7_ready_episode_required"])

        # PreemptedError raised during partial resource stop must propagate to exit 75.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            repo = self._make_fake_repo(tmp_dir / "repo")
            out_dir = tmp_dir / "out-preempt"
            up_called = [False]
            runner_box: list[run_scale.ScaleRunner] = []

            class _PreemptOnStopSampler(_StubSampler):
                def stop(
                    self, *, final_sample: bool = True, require_reads: bool = True
                ) -> dict[str, Any]:
                    self.stopped = True
                    runner_box[0].preempted.set()
                    raise run_scale.PreemptedError("SIGTERM during partial stop")

            cfg = run_scale.RunnerConfig(
                journey="smoke",
                head=SAMPLE_HEAD,
                out_dir=out_dir,
                run_id="smoke-preempt-partial",
                put_lock_file=tmp_dir / "missing-lock",
                lock_file=tmp_dir / "runner.lock",
                skip_probes=True,
                repo_root=repo,
            )

            def preempt_exec(argv: list[str], **_kw: Any) -> run_scale.CmdResult:
                cmd = list(argv)
                if "up" in cmd and "--wait" in cmd:
                    up_called[0] = True
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "ps"] and "-q" in cmd:
                    return run_scale.CmdResult(
                        0, "cid-backend\n" if up_called[0] else ""
                    )
                if "compose" in cmd and "ps" in cmd and "-q" in cmd:
                    return run_scale.CmdResult(0, f"cid-{cmd[-1]}\n")
                if cmd[:3] == ["docker", "image", "inspect"]:
                    return run_scale.CmdResult(0, "sha256:img-1\n")
                if cmd[:2] == ["docker", "inspect"]:
                    if "--format" in cmd and "{{json .Config.Env}}" in cmd:
                        return run_scale.CmdResult(
                            0, json.dumps(["AGENTCC_INTERNAL_API_KEY=local"])
                        )
                    return run_scale.CmdResult(0, "backend=sha256:backend1\n")
                if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                    "seed-manifest.json"
                ):
                    pathlib.Path(cmd[-1]).write_text(
                        json.dumps(
                            {
                                "org_ids": [SAMPLE_ORG_ID],
                                "orgs": [{"organization_id": SAMPLE_ORG_ID}],
                            }
                        ),
                        encoding="utf-8",
                    )
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                    "storage-state.json"
                ):
                    pathlib.Path(cmd[-1]).write_text("{}", encoding="utf-8")
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "run"] and any("smoke.py" in a for a in cmd):
                    return run_scale.CmdResult(
                        1,
                        "",
                        "scale_locust mandatory stop check failed (smoke): smoke_completed_job_required\n",
                    )
                return run_scale.CmdResult(0)

            runner = run_scale.ScaleRunner(
                cfg,
                exec_fn=preempt_exec,
                sampler_factory=_PreemptOnStopSampler,
                install_signals=False,
            )
            runner_box.append(runner)
            self.assertEqual(runner.run(), 75)
            run_doc = json.loads((out_dir / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(run_doc["outcome"], "interrupted")

        # When sampler.stop(require_reads=True) raises RuntimeError after drain, finally must NOT call stop() twice.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            repo = self._make_fake_repo(tmp_dir / "repo")
            out_dir = tmp_dir / "out-stop-once"
            up_called = [False]
            stop_calls = [0]

            class _FailingStopSampler(_StubSampler):
                def stop(
                    self, *, final_sample: bool = True, require_reads: bool = True
                ) -> dict[str, Any]:
                    stop_calls[0] += 1
                    raise RuntimeError("resource sampler coverage failure")

            cfg = run_scale.RunnerConfig(
                journey="j1",
                head=SAMPLE_HEAD,
                out_dir=out_dir,
                run_id="j1-stop-once",
                put_lock_file=tmp_dir / "missing-lock",
                lock_file=tmp_dir / "runner.lock",
                skip_probes=True,
                repo_root=repo,
            )

            def stop_once_exec(argv: list[str], **_kw: Any) -> run_scale.CmdResult:
                cmd = list(argv)
                if "up" in cmd and "--wait" in cmd:
                    up_called[0] = True
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "ps"] and "-q" in cmd:
                    return run_scale.CmdResult(
                        0, "cid-backend\n" if up_called[0] else ""
                    )
                if "compose" in cmd and "ps" in cmd and "-q" in cmd:
                    return run_scale.CmdResult(0, f"cid-{cmd[-1]}\n")
                if cmd[:3] == ["docker", "image", "inspect"]:
                    return run_scale.CmdResult(0, "sha256:img-1\n")
                if cmd[:2] == ["docker", "inspect"]:
                    if "--format" in cmd and "{{json .Config.Env}}" in cmd:
                        return run_scale.CmdResult(
                            0, json.dumps(["AGENTCC_INTERNAL_API_KEY=local"])
                        )
                    return run_scale.CmdResult(0, "backend=sha256:backend1\n")
                if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                    "seed-manifest.json"
                ):
                    pathlib.Path(cmd[-1]).write_text(
                        json.dumps(
                            {
                                "org_ids": [SAMPLE_ORG_ID],
                                "orgs": [{"organization_id": SAMPLE_ORG_ID}],
                            }
                        ),
                        encoding="utf-8",
                    )
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                    "storage-state.json"
                ):
                    pathlib.Path(cmd[-1]).write_text("{}", encoding="utf-8")
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "run"] and any(
                    "j1_sandbox_queuing.py" in a for a in cmd
                ):
                    (out_dir / "load.json").write_text(
                        json.dumps({"schema": "scale-load/1"}), encoding="utf-8"
                    )
                    return run_scale.CmdResult(0)
                if len(cmd) >= 3 and cmd[2] == "drain":
                    return run_scale.CmdResult(0)
                return run_scale.CmdResult(0)

            runner = run_scale.ScaleRunner(
                cfg,
                exec_fn=stop_once_exec,
                sampler_factory=_FailingStopSampler,
                install_signals=False,
            )
            self.assertEqual(runner.run(), 3)
            self.assertEqual(stop_calls[0], 1)

        # SCALE_J7_* tuning env vars are forwarded by safe subprocess env and locust docker argv.
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(
                os.environ,
                {
                    "SCALE_J7_BOOT_RETRIES": "60",
                    "SCALE_J7_BOOT_POLL_SECONDS": "1.5",
                    "SCALE_J7_EPISODE_STEPS": "3",
                },
                clear=False,
            ),
        ):
            safe_env = run_scale.build_safe_subprocess_env()
            self.assertEqual(safe_env["SCALE_J7_BOOT_RETRIES"], "60")
            argv = run_scale.build_locust_docker_argv(
                container_name="proj-locust",
                network="proj_default",
                image="futureagi-scale-locust:e2e-local",
                journey="j7",
                target_url="http://backend",
                gateway_url="http://agentcc-gateway:8080",
                collector_url="http://fi-collector:4318",
                run_dir=pathlib.Path(tmp),
                work_dir=pathlib.Path(tmp),
                seed=42,
            )
            self.assertIn("SCALE_J7_BOOT_RETRIES=60", argv)
            self.assertIn("SCALE_J7_BOOT_POLL_SECONDS=1.5", argv)
            self.assertIn("SCALE_J7_EPISODE_STEPS=3", argv)

    def test_resource_coverage_failure_keeps_resources_json_and_exits_3(self) -> None:
        inspect_payload = json.dumps(
            [
                {
                    "Id": "cid1",
                    "Name": "/proj-backend-1",
                    "Config": {"Labels": {"com.docker.compose.service": "backend"}},
                    "State": {"OOMKilled": False, "Pid": 0},
                    "RestartCount": 0,
                    "HostConfig": {"Memory": 2 * 1024**3},
                }
            ]
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            repo = self._make_fake_repo(tmp_dir / "repo")
            out_dir = tmp_dir / "out-res-cov"
            proc_root = tmp_dir / "proc"
            proc_root.mkdir()
            (proc_root / "vmstat").write_text("oom_kill 1\n", encoding="utf-8")
            (proc_root / "meminfo").write_text(
                "MemTotal:       33554432 kB\nMemAvailable:   25165824 kB\n",
                encoding="utf-8",
            )
            (proc_root / "stat").write_text(
                "\n".join(f"cpu{i} 100 0 100 800 0 0 0 0" for i in range(6)) + "\n",
                encoding="utf-8",
            )
            up_called = [False]
            inspect_calls = [0]

            def sampler_runner(argv: list[str], _timeout: float) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid1\n"
                if argv[:2] == ["docker", "inspect"]:
                    inspect_calls[0] += 1
                    return (0, inspect_payload) if inspect_calls[0] == 1 else (1, "")
                if "psql" in argv:
                    return 0, "10,2\n"
                return 0, ""

            def make_sampler(**kwargs: Any) -> resources.ResourceSampler:
                kwargs["runner"] = sampler_runner
                kwargs["proc_root"] = proc_root
                kwargs["interval_seconds"] = 60.0
                kwargs["clock"] = lambda: 10.0
                s = resources.ResourceSampler(**kwargs)
                s.sample_once()  # warmup succeeds, capturing backend container
                s.set_in_hold(True)
                s.sample_once()  # hold read fails
                s.set_in_hold(False)
                return s

            cfg = run_scale.RunnerConfig(
                journey="smoke",
                head=SAMPLE_HEAD,
                out_dir=out_dir,
                run_id="smoke-cov-fail",
                put_lock_file=tmp_dir / "missing-lock",
                lock_file=tmp_dir / "runner.lock",
                skip_probes=True,
                repo_root=repo,
            )

            def cov_exec(argv: list[str], **_kw: Any) -> run_scale.CmdResult:
                cmd = list(argv)
                if "up" in cmd and "--wait" in cmd:
                    up_called[0] = True
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "ps"] and "-q" in cmd:
                    return run_scale.CmdResult(
                        0, "cid-backend\n" if up_called[0] else ""
                    )
                if "compose" in cmd and "ps" in cmd and "-q" in cmd:
                    return run_scale.CmdResult(0, f"cid-{cmd[-1]}\n")
                if cmd[:3] == ["docker", "image", "inspect"]:
                    return run_scale.CmdResult(0, "sha256:img-1\n")
                if cmd[:2] == ["docker", "inspect"]:
                    if "--format" in cmd and "{{json .Config.Env}}" in cmd:
                        return run_scale.CmdResult(
                            0, json.dumps(["AGENTCC_INTERNAL_API_KEY=local"])
                        )
                    return run_scale.CmdResult(0, "backend=sha256:backend1\n")
                if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                    "seed-manifest.json"
                ):
                    pathlib.Path(cmd[-1]).write_text(
                        json.dumps(
                            {
                                "org_ids": [SAMPLE_ORG_ID],
                                "orgs": [{"organization_id": SAMPLE_ORG_ID}],
                            }
                        ),
                        encoding="utf-8",
                    )
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                    "storage-state.json"
                ):
                    pathlib.Path(cmd[-1]).write_text("{}", encoding="utf-8")
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "run"] and any("smoke.py" in a for a in cmd):
                    (out_dir / "load.json").write_text(
                        json.dumps({"schema": "scale-load/1"}), encoding="utf-8"
                    )
                    return run_scale.CmdResult(0)
                if len(cmd) >= 3 and cmd[2] == "drain":
                    (out_dir / "drain.json").write_text(
                        json.dumps({"schema": "scale-drain/1", "timed_out": False}),
                        encoding="utf-8",
                    )
                    return run_scale.CmdResult(0)
                return run_scale.CmdResult(0)

            stderr_buf = io.StringIO()
            runner = run_scale.ScaleRunner(
                cfg,
                exec_fn=cov_exec,
                sampler_factory=make_sampler,
                install_signals=False,
            )
            with (
                mock.patch.object(resources.time, "sleep", return_value=None),
                mock.patch("sys.stderr", stderr_buf),
            ):
                rc = runner.run()

            self.assertEqual(rc, 3)
            self.assertTrue((out_dir / "run.json").is_file())
            cov_run_doc = json.loads((out_dir / "run.json").read_text(encoding="utf-8"))
            scale_inputs.validate_run(cov_run_doc)
            self.assertEqual(cov_run_doc["outcome"], "failed")
            self.assertEqual(cov_run_doc["exit_code"], 3)
            self.assertTrue((out_dir / "load.json").is_file())
            self.assertTrue((out_dir / "drain.json").is_file())
            self.assertTrue((out_dir / "resources.json").is_file())
            saved_res = json.loads((out_dir / "resources.json").read_text("utf-8"))
            scale_inputs.validate_resources(saved_res)
            self.assertIn("backend", [c["name"] for c in saved_res["containers"]])
            reason = (out_dir / "diagnostics" / "reason.txt").read_text("utf-8")
            self.assertIn("docker container inspect", reason)
            self.assertIn("docker container inspect", stderr_buf.getvalue())

        # When zero container reads ever succeed, resources.json is not written and exit is still 3.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            repo = self._make_fake_repo(tmp_dir / "repo")
            out_dir = tmp_dir / "out-res-zero"
            proc_root = tmp_dir / "proc"
            proc_root.mkdir()
            (proc_root / "vmstat").write_text("oom_kill 1\n", encoding="utf-8")
            (proc_root / "meminfo").write_text(
                "MemTotal:       33554432 kB\nMemAvailable:   25165824 kB\n",
                encoding="utf-8",
            )
            (proc_root / "stat").write_text(
                "\n".join(f"cpu{i} 100 0 100 800 0 0 0 0" for i in range(6)) + "\n",
                encoding="utf-8",
            )
            up_called = [False]

            def zero_container_runner(
                argv: list[str], _timeout: float
            ) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid1\n"
                if argv[:2] == ["docker", "inspect"]:
                    return 1, ""
                if "psql" in argv:
                    return 0, "10,2\n"
                return 0, ""

            def make_zero_sampler(**kwargs: Any) -> resources.ResourceSampler:
                kwargs["runner"] = zero_container_runner
                kwargs["proc_root"] = proc_root
                kwargs["interval_seconds"] = 60.0
                kwargs["clock"] = lambda: 10.0
                kwargs["final_read_retry_sleep"] = 0.0
                return resources.ResourceSampler(**kwargs)

            cfg = run_scale.RunnerConfig(
                journey="smoke",
                head=SAMPLE_HEAD,
                out_dir=out_dir,
                run_id="smoke-cov-zero",
                put_lock_file=tmp_dir / "missing-lock",
                lock_file=tmp_dir / "runner.lock",
                skip_probes=True,
                repo_root=repo,
            )

            def zero_exec(argv: list[str], **_kw: Any) -> run_scale.CmdResult:
                cmd = list(argv)
                if "up" in cmd and "--wait" in cmd:
                    up_called[0] = True
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "ps"] and "-q" in cmd:
                    return run_scale.CmdResult(
                        0, "cid-backend\n" if up_called[0] else ""
                    )
                if "compose" in cmd and "ps" in cmd and "-q" in cmd:
                    return run_scale.CmdResult(0, f"cid-{cmd[-1]}\n")
                if cmd[:3] == ["docker", "image", "inspect"]:
                    return run_scale.CmdResult(0, "sha256:img-1\n")
                if cmd[:2] == ["docker", "inspect"]:
                    if "--format" in cmd and "{{json .Config.Env}}" in cmd:
                        return run_scale.CmdResult(
                            0, json.dumps(["AGENTCC_INTERNAL_API_KEY=local"])
                        )
                    return run_scale.CmdResult(0, "backend=sha256:backend1\n")
                if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                    "seed-manifest.json"
                ):
                    pathlib.Path(cmd[-1]).write_text(
                        json.dumps(
                            {
                                "org_ids": [SAMPLE_ORG_ID],
                                "orgs": [{"organization_id": SAMPLE_ORG_ID}],
                            }
                        ),
                        encoding="utf-8",
                    )
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                    "storage-state.json"
                ):
                    pathlib.Path(cmd[-1]).write_text("{}", encoding="utf-8")
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "run"] and any("smoke.py" in a for a in cmd):
                    (out_dir / "load.json").write_text(
                        json.dumps({"schema": "scale-load/1"}), encoding="utf-8"
                    )
                    return run_scale.CmdResult(0)
                if len(cmd) >= 3 and cmd[2] == "drain":
                    (out_dir / "drain.json").write_text(
                        json.dumps({"schema": "scale-drain/1", "timed_out": False}),
                        encoding="utf-8",
                    )
                    return run_scale.CmdResult(0)
                return run_scale.CmdResult(0)

            runner = run_scale.ScaleRunner(
                cfg,
                exec_fn=zero_exec,
                sampler_factory=make_zero_sampler,
                install_signals=False,
            )
            self.assertEqual(runner.run(), 3)
            self.assertFalse((out_dir / "resources.json").exists())
            self.assertTrue((out_dir / "run.json").is_file())
            zero_run_doc = json.loads(
                (out_dir / "run.json").read_text(encoding="utf-8")
            )
            scale_inputs.validate_run(zero_run_doc)
            self.assertEqual(zero_run_doc["outcome"], "failed")
            self.assertEqual(zero_run_doc["exit_code"], 3)

    def test_healthy_run_write_failure_reports_write_error_not_locust_table(
        self,
    ) -> None:
        locust_stderr_with_table = (
            "Traceback (most recent call last):\n"
            '  File "/opt/scale/common.py", line 1221, in _on_test_stop\n'
            "    self.collector.write_outputs(load_out, handoff_out)\n"
            "PermissionError: [Errno 13] Permission denied: '/out/load.json'\n"
            "[2026-12-24 06:00:00,123] scale-locust/INFO/locust.main: Shutting down (exit code 2)\n"
            "Type     Name                     # reqs      # fails |    Avg     Min     Max    Med |   req/s  failures/s\n"
            "--------|-----------------------|-------|-------------|-------|-------|-------|-------|--------|-----------\n"
            "GET      smoke_list                  100     0(0.00%) |     12       5      40     10 |    5.00        0.00\n"
            "--------|-----------------------|-------|-------------|-------|-------|-------|-------|--------|-----------\n"
            "         Aggregated                  100     0(0.00%) |     12       5      40     10 |    5.00        0.00\n"
            "\n"
            "Response time percentiles (approximated)\n"
            "Type     Name                        50%    66%    75%    80%    90%    95%    98%    99%  99.9% 99.99%   100% # reqs\n"
            "--------|-------------------------|-------|------|------|------|------|------|------|------|------|------|------|------\n"
            "         Aggregated                   10     12     15     16     20     25     30     35     40     40     40    100\n"
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            repo = self._make_fake_repo(tmp_dir / "repo")
            out_dir = tmp_dir / "out-write-err"
            up_called = [False]
            cfg = run_scale.RunnerConfig(
                journey="smoke",
                head=SAMPLE_HEAD,
                out_dir=out_dir,
                run_id="smoke-write-err",
                put_lock_file=tmp_dir / "missing-lock",
                lock_file=tmp_dir / "runner.lock",
                skip_probes=True,
                repo_root=repo,
            )

            def write_err_exec(argv: list[str], **_kw: Any) -> run_scale.CmdResult:
                cmd = list(argv)
                if "up" in cmd and "--wait" in cmd:
                    up_called[0] = True
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "ps"] and "-q" in cmd:
                    return run_scale.CmdResult(
                        0, "cid-backend\n" if up_called[0] else ""
                    )
                if "compose" in cmd and "ps" in cmd and "-q" in cmd:
                    return run_scale.CmdResult(0, f"cid-{cmd[-1]}\n")
                if cmd[:3] == ["docker", "image", "inspect"]:
                    return run_scale.CmdResult(0, "sha256:img-1\n")
                if cmd[:2] == ["docker", "inspect"]:
                    if "--format" in cmd and "{{json .Config.Env}}" in cmd:
                        return run_scale.CmdResult(
                            0, json.dumps(["AGENTCC_INTERNAL_API_KEY=local"])
                        )
                    return run_scale.CmdResult(0, "backend=sha256:backend1\n")
                if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                    "seed-manifest.json"
                ):
                    pathlib.Path(cmd[-1]).write_text(
                        json.dumps(
                            {
                                "org_ids": [SAMPLE_ORG_ID],
                                "orgs": [{"organization_id": SAMPLE_ORG_ID}],
                            }
                        ),
                        encoding="utf-8",
                    )
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                    "storage-state.json"
                ):
                    pathlib.Path(cmd[-1]).write_text("{}", encoding="utf-8")
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "run"] and any("smoke.py" in a for a in cmd):
                    return run_scale.CmdResult(2, "", locust_stderr_with_table)
                return run_scale.CmdResult(0)

            stderr_buf = io.StringIO()
            runner = run_scale.ScaleRunner(
                cfg,
                exec_fn=write_err_exec,
                sampler_factory=_StubSampler,
                install_signals=False,
            )
            with mock.patch("sys.stderr", stderr_buf):
                rc = runner.run()

            self.assertEqual(rc, 3)
            self.assertTrue((out_dir / "run.json").is_file())
            write_err_run = json.loads(
                (out_dir / "run.json").read_text(encoding="utf-8")
            )
            scale_inputs.validate_run(write_err_run)
            self.assertEqual(write_err_run["outcome"], "failed")
            self.assertEqual(write_err_run["exit_code"], 3)
            reason = (out_dir / "diagnostics" / "reason.txt").read_text("utf-8")
            self.assertIn(
                "PermissionError: [Errno 13] Permission denied: '/out/load.json'",
                reason,
            )
            self.assertIn(
                "PermissionError: [Errno 13] Permission denied: '/out/load.json'",
                stderr_buf.getvalue(),
            )
            self.assertNotIn("Aggregated", reason)
            self.assertNotIn("Aggregated", stderr_buf.getvalue())

        # Structured write-error line takes precedence over table noise and redacts secrets.
        structured_stderr = (
            "scale_locust output write failed (smoke): PermissionError: [Errno 13] "
            "Permission denied: '/out/load.json' Authorization: Bearer secret-write-tok-999\n"
            "Aggregated 100 0(0.00%) | 12 5 40 10 | 5.00 0.00\n"
        )
        extracted = run_scale._extract_locust_error_summary(
            run_scale.redact_diagnostics_text(structured_stderr)
        )
        self.assertIsNotNone(extracted)
        assert extracted is not None
        self.assertIn(
            "scale_locust output write failed (smoke): PermissionError:", extracted
        )
        self.assertNotIn("secret-write-tok-999", extracted)
        self.assertNotIn("Aggregated", extracted)

    def test_preemption_writes_interrupted_75_skips_drain_and_tears_down(self) -> None:
        rc, calls, out_dir, run_doc = self._run_with_drain_behavior(
            preempt_during_locust=True
        )
        self.assertEqual(rc, 75)
        scale_inputs.validate_run(run_doc)
        self.assertEqual(run_doc["outcome"], "interrupted")
        self.assertEqual(run_doc["exit_code"], 75)
        self.assertFalse(any(len(c) >= 3 and c[2] == "drain" for c in calls))
        self.assertTrue(any("down" in c and "-v" in c for c in calls))
        self.assertIs(_StubSampler.instances[-1].stop_final_sample, False)
        # Feeding interrupted run.json to scale_check check must exit 75.
        check_rc = scale_check.main(["check", str(out_dir)])
        self.assertEqual(check_rc, 75)

    def test_compose_command_layers_scale_env_and_three_compose_files(self) -> None:
        argv = run_scale.build_compose_base_argv(
            repo_root=REPO_ROOT, compose_project="futureagi-scale-j1"
        )
        self.assertIn("--env-file", argv)
        env_idx = argv.index("--env-file") + 1
        self.assertTrue(argv[env_idx].endswith("e2e/stack/scale.env"))
        files = [argv[i + 1] for i, tok in enumerate(argv) if tok == "-f"]
        self.assertEqual(
            [pathlib.Path(f).name for f in files],
            [
                "docker-compose.distributed.yml",
                "docker-compose.e2e.yml",
                "docker-compose.scale.yml",
            ],
        )

    def test_docker_cpu_and_memory_pinning_on_locust_and_probe_argvs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            locust_argv = run_scale.build_locust_docker_argv(
                container_name="proj-locust",
                network="proj_default",
                image="futureagi-scale-locust:latest",
                journey="j1",
                target_url="http://backend:8000",
                gateway_url="http://agentcc-gateway:8080",
                collector_url="http://fi-collector:4318",
                run_dir=tmp_dir,
                work_dir=tmp_dir,
                seed=42,
            )
            self.assertIn("--cpuset-cpus=6", locust_argv)
            self.assertIn("--cpus=1.0", locust_argv)
            self.assertIn("--user", locust_argv)
            self.assertIn("--exit-code-on-error", locust_argv)
            self.assertEqual(
                locust_argv[locust_argv.index("--exit-code-on-error") + 1], "0"
            )
            self.assertIn("--stop-timeout", locust_argv)
            self.assertEqual(locust_argv[locust_argv.index("--stop-timeout") + 1], "30")
            self.assertIn("proj_default", locust_argv)

            probe_argv = run_scale.build_probe_docker_argv(
                container_name="proj-probe",
                network="proj_default",
                image="futureagi-scale-probe:latest",
                journey="j1",
                frontend_url="http://frontend:3000",
                run_dir=tmp_dir,
                work_dir=tmp_dir,
                duration_seconds=110,
            )
            self.assertIn("--cpuset-cpus=7", probe_argv)
            self.assertIn("--cpus=1.0", probe_argv)
            self.assertIn("--user", probe_argv)
            self.assertIn("--memory=2g", probe_argv)
            self.assertIn("--shm-size=512m", probe_argv)
            self.assertIn("proj_default", probe_argv)

            with (
                mock.patch("os.getuid", return_value=0),
                mock.patch("os.getgid", return_value=0),
            ):
                root_probe_argv = run_scale.build_probe_docker_argv(
                    container_name="proj-probe",
                    network="proj_default",
                    image="futureagi-scale-probe:latest",
                    journey="j1",
                    frontend_url="http://frontend:3000",
                    run_dir=tmp_dir,
                    work_dir=tmp_dir,
                    duration_seconds=110,
                )
            self.assertNotIn("--user", root_probe_argv)

    def test_hardening_defaults_compose_validation_and_timeout_bytes(self) -> None:
        self.assertIsNone(run_scale.DEFAULT_PUT_LOCK_FILE)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SCALE_E2E_PUT_LOCK_FILE", None)
            parsed = run_scale.parse_args(
                ["--journey", "j1", "--head", SAMPLE_HEAD, "--out", "/tmp/scale-out"]
            )
            self.assertEqual(parsed.put_lock_file, "")

        for bad_proj in ("-evil", "--flag", "bad proj", ""):
            with self.assertRaises(run_scale.RunnerRefusedError, msg=bad_proj):
                run_scale.build_compose_base_argv(
                    repo_root=REPO_ROOT, compose_project=bad_proj
                )
        for bad_env in ("/etc/passwd", "../outside.env", "a/../../outside.env"):
            with self.assertRaises(run_scale.RunnerRefusedError, msg=bad_env):
                run_scale.build_compose_base_argv(
                    repo_root=REPO_ROOT,
                    compose_project="futureagi-scale-j1",
                    env_file=bad_env,
                )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            cfg = run_scale.RunnerConfig(
                journey="j1",
                head=SAMPLE_HEAD,
                out_dir=tmp_dir / "out",
                compose_project="-bad-project",
                lock_file=tmp_dir / "runner.lock",
                repo_root=self._make_fake_repo(tmp_dir / "repo"),
            )
            runner = run_scale.ScaleRunner(
                cfg, sampler_factory=_StubSampler, install_signals=False
            )
            self.assertEqual(runner.run(), 3)

        timeout_exc = subprocess.TimeoutExpired(
            cmd=["fake"], timeout=1.0, output=b"partial-out", stderr=b"partial-err"
        )
        with mock.patch("subprocess.run", side_effect=timeout_exc):
            res = run_scale._default_exec(["fake"], timeout=1.0)
        self.assertEqual(res.returncode, 124)
        self.assertEqual(res.stdout, "partial-out")
        self.assertEqual(res.stderr, "partial-err")

    def test_root_bridge_keeps_top_level_0700_stages_probes_and_survives_corrupt_probes(
        self,
    ) -> None:
        import stat
        import threading

        for mode in ("valid", "corrupt"):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = pathlib.Path(tmp)
                repo = self._make_fake_repo(tmp_dir / "repo")
                out_dir = tmp_dir / "out"
                probe_done = threading.Event()
                observed_modes: dict[str, int] = {}

                cfg = run_scale.RunnerConfig(
                    journey="smoke",
                    head=SAMPLE_HEAD,
                    out_dir=out_dir,
                    run_id=f"smoke-root-{mode}",
                    lock_file=tmp_dir / "runner.lock",
                    skip_probes=False,
                    repo_root=repo,
                )
                up_called = [False]

                def fake_exec(
                    argv: list[str],
                    *,
                    _mode: str = mode,
                    _out_dir: pathlib.Path = out_dir,
                    _probe_done: threading.Event = probe_done,
                    _observed_modes: dict[str, int] = observed_modes,
                    _up_called: list[bool] = up_called,
                    **_kw: Any,
                ) -> run_scale.CmdResult:
                    cmd = list(argv)
                    if "up" in cmd and "--wait" in cmd:
                        _up_called[0] = True
                        return run_scale.CmdResult(0)
                    if cmd[:2] == ["docker", "ps"] and "-q" in cmd:
                        return run_scale.CmdResult(
                            0, "cid-backend\n" if _up_called[0] else ""
                        )
                    if "compose" in cmd and "ps" in cmd and "-q" in cmd:
                        return run_scale.CmdResult(0, f"cid-{cmd[-1]}\n")
                    if cmd[:3] == ["docker", "image", "inspect"]:
                        return run_scale.CmdResult(0, "sha256:runner1\n")
                    if cmd[:2] == ["docker", "inspect"]:
                        if "--format" in cmd and "{{json .Config.Env}}" in cmd:
                            return run_scale.CmdResult(
                                0, json.dumps(["AGENTCC_INTERNAL_API_KEY=local"])
                            )
                        return run_scale.CmdResult(0, "backend=sha256:backend1\n")
                    if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                        "seed-manifest.json"
                    ):
                        pathlib.Path(cmd[-1]).write_text(
                            json.dumps(
                                {
                                    "org_ids": [SAMPLE_ORG_ID],
                                    "orgs": [{"organization_id": SAMPLE_ORG_ID}],
                                }
                            ),
                            encoding="utf-8",
                        )
                        return run_scale.CmdResult(0)
                    if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                        "storage-state.json"
                    ):
                        pathlib.Path(cmd[-1]).write_text("{}", encoding="utf-8")
                        return run_scale.CmdResult(0)
                    if (
                        cmd[:2] == ["docker", "run"]
                        and "futureagi-scale-probe:e2e-local" in cmd
                    ):
                        out_mount = next(
                            cmd[i + 1]
                            for i, tok in enumerate(cmd)
                            if tok == "-v" and cmd[i + 1].endswith(":/out")
                        )
                        probe_out_host = pathlib.Path(out_mount.rsplit(":/out", 1)[0])
                        _observed_modes["root_tmp"] = stat.S_IMODE(
                            probe_out_host.parent.stat().st_mode
                        )
                        _observed_modes["probe_out"] = stat.S_IMODE(
                            probe_out_host.stat().st_mode
                        )
                        content = (
                            json.dumps(
                                {
                                    "schema": "scale-probes/1",
                                    "journey": "smoke",
                                    "route": "/dashboard",
                                    "probe_count": 2,
                                    "main_content_p95_ms": 100.0,
                                    "first_click_p95_ms": 20.0,
                                    "page_errors": 0,
                                }
                            )
                            if _mode == "valid"
                            else "{corrupt"
                        )
                        (probe_out_host / "probes.json").write_text(
                            content, encoding="utf-8"
                        )
                        _probe_done.set()
                        return run_scale.CmdResult(0)
                    if cmd[:2] == ["docker", "run"] and any(
                        "smoke.py" in a for a in cmd
                    ):
                        _probe_done.wait(timeout=3.0)
                        (_out_dir / "load.json").write_text(
                            json.dumps({"schema": "scale-load/1"}), encoding="utf-8"
                        )
                        return run_scale.CmdResult(0)
                    if len(cmd) >= 3 and cmd[2] == "drain":
                        out_idx = cmd.index("--out") + 1
                        pathlib.Path(cmd[out_idx]).write_text(
                            json.dumps(
                                {
                                    "schema": "scale-drain/1",
                                    "journey": "smoke",
                                    "in_flight": 0,
                                    "failed_count": 0,
                                    "reaped_count": 0,
                                    "total_terminal": 5,
                                    "drain_seconds": 1.0,
                                    "details": {
                                        "checks": [],
                                        "infra": [],
                                        "timed_out": False,
                                    },
                                }
                            ),
                            encoding="utf-8",
                        )
                        return run_scale.CmdResult(0)
                    return run_scale.CmdResult(0)

                env_patch = {
                    "SCALE_WARMUP_SECONDS": "0",
                    "SCALE_RAMP_STEP_SECONDS": "0",
                    "SCALE_HOLD_SECONDS": "10",
                    "SCALE_BURST_SECONDS": "0",
                }
                with (
                    mock.patch.dict(os.environ, env_patch, clear=False),
                    mock.patch("os.getuid", return_value=0),
                    mock.patch("os.getgid", return_value=0),
                ):
                    runner = run_scale.ScaleRunner(
                        cfg,
                        exec_fn=fake_exec,
                        sampler_factory=_StubSampler,
                        install_signals=False,
                    )
                    rc = runner.run()

                self.assertEqual(rc, 0, mode)
                self.assertEqual(observed_modes["root_tmp"], 0o700, mode)
                self.assertEqual(observed_modes["probe_out"], 0o1777, mode)
                if mode == "valid":
                    self.assertTrue((out_dir / "probes.json").is_file())
                    self.assertFalse(
                        (out_dir / "diagnostics" / "probe-warning.txt").exists()
                    )
                else:
                    self.assertFalse((out_dir / "probes.json").exists())
                    warning = (out_dir / "diagnostics" / "probe-warning.txt").read_text(
                        encoding="utf-8"
                    )
                    self.assertIn("failed to stage probes.json", warning)

    def test_real_sigterm_handler_writes_interrupted_75_and_restores_handler(
        self,
    ) -> None:
        import signal

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            repo = self._make_fake_repo(tmp_dir / "repo")
            out_dir = tmp_dir / "out"
            calls: list[list[str]] = []
            prev_term = signal.getsignal(signal.SIGTERM)

            cfg = run_scale.RunnerConfig(
                journey="j1",
                head=SAMPLE_HEAD,
                out_dir=out_dir,
                run_id="j1-sigterm-test",
                put_lock_file=tmp_dir / "missing-lock",
                lock_file=tmp_dir / "runner.lock",
                skip_probes=True,
                repo_root=repo,
            )

            def fake_exec(argv: list[str], **_kw: Any) -> run_scale.CmdResult:
                calls.append(list(argv))
                cmd = list(argv)
                if cmd[:2] == ["docker", "ps"] and "-q" in cmd:
                    return run_scale.CmdResult(0, "")
                if "up" in cmd and "--wait" in cmd:
                    os.kill(os.getpid(), signal.SIGTERM)
                elif cmd[:3] == ["docker", "rm", "-f"]:
                    # A second SIGTERM during teardown must NOT abort compose down.
                    os.kill(os.getpid(), signal.SIGTERM)
                return run_scale.CmdResult(0)

            runner = run_scale.ScaleRunner(
                cfg,
                exec_fn=fake_exec,
                sampler_factory=_StubSampler,
                install_signals=True,
            )
            rc = runner.run()
            self.assertEqual(rc, 75)
            self.assertIs(signal.getsignal(signal.SIGTERM), prev_term)
            run_doc = json.loads((out_dir / "run.json").read_text(encoding="utf-8"))
            scale_inputs.validate_run(run_doc)
            self.assertEqual(run_doc["outcome"], "interrupted")
            self.assertEqual(run_doc["exit_code"], 75)
            self.assertTrue(any("down" in c and "-v" in c for c in calls))

    def test_preflight_gateway_secret_leak_refuses_and_tears_down(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            repo = self._make_fake_repo(tmp_dir / "repo")
            out_dir = tmp_dir / "out"
            calls: list[list[str]] = []
            cfg = run_scale.RunnerConfig(
                journey="j1",
                head=SAMPLE_HEAD,
                out_dir=out_dir,
                put_lock_file=tmp_dir / "missing-lock",
                lock_file=tmp_dir / "runner.lock",
                skip_probes=True,
                repo_root=repo,
            )
            up_called = [False]

            def fake_exec(argv: list[str], **_kw: Any) -> run_scale.CmdResult:
                calls.append(list(argv))
                cmd = list(argv)
                if "up" in cmd and "--wait" in cmd:
                    up_called[0] = True
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "ps"] and "-q" in cmd:
                    return run_scale.CmdResult(
                        0, "cid-backend\n" if up_called[0] else ""
                    )
                if "compose" in cmd and "ps" in cmd and "-q" in cmd:
                    return run_scale.CmdResult(0, f"cid-{cmd[-1]}\n")
                if cmd[:2] == ["docker", "inspect"]:
                    if "--format" in cmd and "{{json .Config.Env}}" in cmd:
                        return run_scale.CmdResult(
                            0, json.dumps(["AWS_SECRET_ACCESS_KEY=leaked"])
                        )
                    return run_scale.CmdResult(0, "backend=sha256:backend1\n")
                return run_scale.CmdResult(0)

            runner = run_scale.ScaleRunner(
                cfg,
                exec_fn=fake_exec,
                sampler_factory=_StubSampler,
                install_signals=False,
            )
            rc = runner.run()
            self.assertEqual(rc, 3)
            self.assertTrue(any("down" in c and "-v" in c for c in calls))
            self.assertTrue((out_dir / "diagnostics" / "reason.txt").is_file())

    def test_in_flight_without_timeout_still_captures_diagnostics_and_exits_0(
        self,
    ) -> None:
        drain_payload = {
            "schema": "scale-drain/1",
            "journey": "j1",
            "in_flight": 1,
            "failed_count": 0,
            "reaped_count": 0,
            "total_terminal": 10,
            "drain_seconds": 15.0,
            "details": {"checks": [], "infra": [], "timed_out": False},
        }
        rc, calls, out_dir, run_doc = self._run_with_drain_behavior(
            drain_rc=0, drain_payload=drain_payload
        )
        self.assertEqual(rc, 0)
        self.assertEqual(run_doc["outcome"], "completed")
        self.assertIn("images", run_doc)
        self.assertEqual(run_doc["images"].get("backend"), "sha256:backend1")
        self.assertTrue((out_dir / "diagnostics" / "compose-ps.txt").is_file())
        self.assertTrue(any("down" in c and "-v" in c for c in calls))

    def test_default_urls_and_collector_auth_match_real_service_rules(self) -> None:
        import re

        be_ep = (REPO_ROOT / "futureagi" / "entrypoint.sh").read_text(encoding="utf-8")
        be_port = int(re.search(r"--port\s+(\d+)", be_ep).group(1))
        fe_ep = (REPO_ROOT / "frontend" / "docker-entrypoint.sh").read_text(
            encoding="utf-8"
        )
        fe_port = int(re.search(r"FRONTEND_HTTP_PORT:-(\d+)", fe_ep).group(1))
        expected_be = "http://backend" if be_port == 80 else f"http://backend:{be_port}"
        expected_fe = f"http://frontend:{fe_port}"

        cfg = run_scale.RunnerConfig(
            journey="j1", head=SAMPLE_HEAD, out_dir=pathlib.Path("/tmp/x")
        )
        self.assertEqual(cfg.target_url, expected_be)
        self.assertEqual(cfg.frontend_url, expected_fe)
        self.assertEqual(cfg.locust_image, "futureagi-scale-locust:e2e-local")
        self.assertEqual(cfg.probe_image, "futureagi-scale-probe:e2e-local")
        parsed = run_scale.parse_args(
            ["--journey", "j1", "--head", SAMPLE_HEAD, "--out", "/tmp/x"]
        )
        self.assertEqual(parsed.target_url, expected_be)
        self.assertEqual(parsed.frontend_url, expected_fe)

        admin_auth_go = (
            REPO_ROOT / "fi-collector" / "cmd" / "fi-collector" / "admin_auth.go"
        ).read_text(encoding="utf-8")
        self.assertIn("FI_COLLECTOR_ADMIN_TOKEN", admin_auth_go)
        lag_script = drain_config._fi_collector_lag_script("http://fi-collector:9464")
        self.assertIn("FI_COLLECTOR_ADMIN_TOKEN", lag_script)
        self.assertIn("Authorization", lag_script)
        gw_script = drain_config._gateway_webhook_unflushed_script(
            "http://agentcc-gateway:8080"
        )
        self.assertIn("AGENTCC_ADMIN_TOKEN", gw_script)
        self.assertIn("Authorization", gw_script)

    def test_drain_metrics_scripts_require_bearer_token_against_real_http_server(
        self,
    ) -> None:
        import http.server
        import threading

        collector_tok = "scale-collector-token-test-1234567890"
        gw_tok = "scale-gateway-token-test-1234567890"

        class _MetricsHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                auth = self.headers.get("Authorization", "")
                if self.path == "/metrics":
                    if auth != f"Bearer {collector_tok}":
                        self.send_response(401)
                        self.end_headers()
                        return
                    body = (
                        b"fi_collector_writer_rows_accepted_total 10\n"
                        b"fi_collector_writer_rows_inserted_total 3\n"
                    )
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/-/metrics":
                    if auth != f"Bearer {gw_tok}":
                        self.send_response(401)
                        self.end_headers()
                        return
                    body = (
                        b"agentcc_log_flusher_buffer_records 4\n"
                        b"agentcc_log_flusher_spill_records 0\n"
                        b"agentcc_log_flusher_dropped_records_total 0\n"
                    )
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MetricsHandler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            lag_script = drain_config._fi_collector_lag_script(base)
            gw_script = drain_config._gateway_webhook_unflushed_script(base)

            no_auth_lag = subprocess.run(
                [sys.executable, "-c", lag_script],
                env={"PATH": os.environ.get("PATH", "")},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(no_auth_lag.returncode, 0)

            ok_lag = subprocess.run(
                [sys.executable, "-c", lag_script],
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "FI_COLLECTOR_ADMIN_TOKEN": collector_tok,
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok_lag.returncode, 0, ok_lag.stderr)
            self.assertEqual(ok_lag.stdout.strip(), "7")

            no_auth_gw = subprocess.run(
                [sys.executable, "-c", gw_script],
                env={"PATH": os.environ.get("PATH", "")},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(no_auth_gw.returncode, 0)

            ok_gw = subprocess.run(
                [sys.executable, "-c", gw_script],
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "AGENTCC_ADMIN_TOKEN": gw_tok,
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok_gw.returncode, 0, ok_gw.stderr)
            self.assertEqual(ok_gw.stdout.strip(), "4")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_gateway_webhook_unflushed_script_fails_closed_on_missing_or_invalid_metrics(
        self,
    ) -> None:
        import http.server
        import threading

        gw_tok = "scale-gateway-token-test-1234567890"
        payloads = {
            "/empty/-/metrics": b"",
            "/unrelated/-/metrics": b"process_cpu_seconds_total 12.5\n",
            "/partial/-/metrics": b"agentcc_log_flusher_buffer_records 0\n",
            "/missing-dropped/-/metrics": (
                b"agentcc_log_flusher_buffer_records 0\n"
                b"agentcc_log_flusher_spill_records 0\n"
            ),
            "/missing-val/-/metrics": (
                b"agentcc_log_flusher_buffer_records\n"
                b"agentcc_log_flusher_spill_records 0\n"
                b"agentcc_log_flusher_dropped_records_total 0\n"
            ),
            "/nan/-/metrics": (
                b"agentcc_log_flusher_buffer_records NaN\n"
                b"agentcc_log_flusher_spill_records 0\n"
                b"agentcc_log_flusher_dropped_records_total 0\n"
            ),
            "/inf/-/metrics": (
                b"agentcc_log_flusher_buffer_records Inf\n"
                b"agentcc_log_flusher_spill_records 0\n"
                b"agentcc_log_flusher_dropped_records_total 0\n"
            ),
            "/neg/-/metrics": (
                b"agentcc_log_flusher_buffer_records -1\n"
                b"agentcc_log_flusher_spill_records 0\n"
                b"agentcc_log_flusher_dropped_records_total 0\n"
            ),
            "/bad/-/metrics": (
                b"agentcc_log_flusher_buffer_records nope\n"
                b"agentcc_log_flusher_spill_records 0\n"
                b"agentcc_log_flusher_dropped_records_total 0\n"
            ),
            "/bad-spool/-/metrics": (
                b"agentcc_log_flusher_buffer_records 0\n"
                b"agentcc_log_flusher_spill_records 0\n"
                b"agentcc_log_flusher_dropped_records_total 0\n"
                b"agentcc_logspool_pending_batches -inf\n"
            ),
            "/dropped-flusher/-/metrics": (
                b"agentcc_log_flusher_buffer_records 0\n"
                b"agentcc_log_flusher_spill_records 0\n"
                b"agentcc_log_flusher_dropped_records_total 2\n"
            ),
            "/dropped-spool/-/metrics": (
                b"agentcc_log_flusher_buffer_records 0\n"
                b"agentcc_log_flusher_spill_records 0\n"
                b"agentcc_log_flusher_dropped_records_total 0\n"
                b'agentcc_logspool_dropped_batches_total{reason="retry exhausted"} 1\n'
            ),
            "/flusher-only/-/metrics": (
                b"   \n"
                b"# comment\n"
                b"agentcc_log_flusher_buffer_records 2\n"
                b"agentcc_log_flusher_spill_records 3\n"
                b"agentcc_log_flusher_dropped_records_total 0\n"
            ),
            "/with-spool/-/metrics": (
                b"   \n"
                b"agentcc_log_flusher_buffer_records 2\n"
                b"agentcc_log_flusher_spill_records 3\n"
                b"agentcc_log_flusher_dropped_records_total 0\n"
                b"agentcc_logspool_pending_batches 5\n"
                b'agentcc_logspool_dropped_batches_total{reason="retry exhausted"} 0\n'
            ),
        }

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.headers.get("Authorization") != f"Bearer {gw_tok}":
                    self.send_response(401)
                    self.end_headers()
                    return
                body = payloads.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        env = {
            "PATH": os.environ.get("PATH", ""),
            "AGENTCC_ADMIN_TOKEN": gw_tok,
        }
        try:
            for prefix in (
                "/empty",
                "/unrelated",
                "/partial",
                "/missing-dropped",
                "/missing-val",
                "/nan",
                "/inf",
                "/neg",
                "/bad",
                "/bad-spool",
                "/dropped-flusher",
                "/dropped-spool",
            ):
                script = drain_config._gateway_webhook_unflushed_script(
                    f"http://127.0.0.1:{port}{prefix}"
                )
                proc = subprocess.run(
                    [sys.executable, "-c", script],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(
                    proc.returncode,
                    0,
                    f"expected failure for {prefix}, got stdout={proc.stdout!r}",
                )

            for prefix, expected in (("/flusher-only", "5"), ("/with-spool", "10")):
                script = drain_config._gateway_webhook_unflushed_script(
                    f"http://127.0.0.1:{port}{prefix}"
                )
                proc = subprocess.run(
                    [sys.executable, "-c", script],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), expected)
        finally:
            srv.shutdown()
            srv.server_close()

        self.assertIn("worker-webhooks", run_scale.PYTHON_PREFLIGHT_SERVICES)

    def test_teardown_stack_timeout_and_loud_cleanup_failure_on_failed_and_ok_runs(
        self,
    ) -> None:
        self.assertGreaterEqual(run_scale.COMPOSE_DOWN_TIMEOUT_SECONDS, 420.0)

        for locust_rc, expected_reason_fragment in (
            (2, "smoke_completed_job_required"),
            (0, "docker compose down failed"),
        ):
            with (
                self.subTest(locust_rc=locust_rc),
                tempfile.TemporaryDirectory() as tmp,
            ):
                tmp_dir = pathlib.Path(tmp)
                repo = self._make_fake_repo(tmp_dir / "repo")
                out_dir = tmp_dir / "out-teardown"
                up_called = [False]
                down_timeouts: list[float | None] = []
                cfg = run_scale.RunnerConfig(
                    journey="smoke",
                    head=SAMPLE_HEAD,
                    out_dir=out_dir,
                    run_id=f"smoke-td-{locust_rc}",
                    put_lock_file=tmp_dir / "missing-lock",
                    lock_file=tmp_dir / "runner.lock",
                    skip_probes=True,
                    repo_root=repo,
                )

                def td_exec(
                    argv: list[str],
                    *,
                    _up_called: list[bool] = up_called,
                    _down_timeouts: list[float | None] = down_timeouts,
                    _out_dir: pathlib.Path = out_dir,
                    _locust_rc: int = locust_rc,
                    **kw: Any,
                ) -> run_scale.CmdResult:
                    cmd = list(argv)
                    if "up" in cmd and "--wait" in cmd:
                        _up_called[0] = True
                        return run_scale.CmdResult(0)
                    if "down" in cmd and "-v" in cmd:
                        _down_timeouts.append(kw.get("timeout"))
                        return run_scale.CmdResult(
                            124,
                            "Container worker-simulation-runner Stopping",
                            "command timed out after 420s Authorization: Bearer secret-down-tok-999\n",
                        )
                    if cmd[:2] == ["docker", "ps"] and "-q" in cmd:
                        return run_scale.CmdResult(
                            0, "cid-backend\n" if _up_called[0] else ""
                        )
                    if "compose" in cmd and "ps" in cmd and "-q" in cmd:
                        return run_scale.CmdResult(0, f"cid-{cmd[-1]}\n")
                    if cmd[:3] == ["docker", "image", "inspect"]:
                        return run_scale.CmdResult(0, "sha256:img-1\n")
                    if cmd[:2] == ["docker", "inspect"]:
                        if "--format" in cmd and "{{json .Config.Env}}" in cmd:
                            return run_scale.CmdResult(
                                0, json.dumps(["AGENTCC_INTERNAL_API_KEY=local"])
                            )
                        return run_scale.CmdResult(0, "backend=sha256:backend1\n")
                    if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                        "seed-manifest.json"
                    ):
                        pathlib.Path(cmd[-1]).write_text(
                            json.dumps(
                                {
                                    "org_ids": [SAMPLE_ORG_ID],
                                    "orgs": [{"organization_id": SAMPLE_ORG_ID}],
                                }
                            ),
                            encoding="utf-8",
                        )
                        return run_scale.CmdResult(0)
                    if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                        "storage-state.json"
                    ):
                        pathlib.Path(cmd[-1]).write_text("{}", encoding="utf-8")
                        return run_scale.CmdResult(0)
                    if cmd[:2] == ["docker", "run"] and any(
                        "smoke.py" in a for a in cmd
                    ):
                        work_mount = next(
                            cmd[i + 1]
                            for i, tok in enumerate(cmd)
                            if tok == "-v" and cmd[i + 1].endswith(":/work:rw")
                        )
                        work_host = pathlib.Path(work_mount.rsplit(":/work:rw", 1)[0])
                        (work_host / "load-handoff.json").write_text(
                            json.dumps(
                                {
                                    "journey": "smoke",
                                    "intentional_failures": 4,
                                    "failed_stop_checks": (
                                        ["smoke_completed_job_required"]
                                        if _locust_rc != 0
                                        else []
                                    ),
                                }
                            ),
                            encoding="utf-8",
                        )
                        (_out_dir / "load.json").write_text(
                            json.dumps(
                                {
                                    "schema": "scale-load/1",
                                    "journey": "smoke",
                                    "phases": {"hold": {"requests": []}},
                                }
                            ),
                            encoding="utf-8",
                        )
                        if _locust_rc != 0:
                            return run_scale.CmdResult(
                                _locust_rc,
                                "",
                                "scale_locust mandatory stop check failed (smoke): smoke_completed_job_required\n",
                            )
                        return run_scale.CmdResult(0)
                    if len(cmd) >= 3 and cmd[2] == "drain":
                        (_out_dir / "drain.json").write_text(
                            json.dumps(
                                {
                                    "schema": "scale-drain/1",
                                    "journey": "smoke",
                                    "in_flight": 0,
                                    "failed_count": 0,
                                    "reaped_count": 0,
                                    "total_terminal": 1,
                                    "drain_seconds": 1.0,
                                    "details": {
                                        "checks": [],
                                        "infra": [],
                                        "timed_out": False,
                                    },
                                }
                            ),
                            encoding="utf-8",
                        )
                        return run_scale.CmdResult(0)
                    return run_scale.CmdResult(0)

                stderr_buf = io.StringIO()
                runner = run_scale.ScaleRunner(
                    cfg,
                    exec_fn=td_exec,
                    sampler_factory=_StubSampler,
                    install_signals=False,
                )
                with mock.patch("sys.stderr", stderr_buf):
                    rc = runner.run()

                self.assertEqual(rc, 3)
                self.assertEqual(len(down_timeouts), 1)
                self.assertGreaterEqual(down_timeouts[0] or 0.0, 420.0)
                td_err = out_dir / "diagnostics" / "teardown-error.txt"
                self.assertTrue(
                    td_err.is_file(), "teardown-error.txt must always be written"
                )
                td_text = td_err.read_text(encoding="utf-8")
                self.assertIn("rc=124", td_text)
                self.assertIn("timed out", td_text)
                self.assertNotIn("secret-down-tok-999", td_text)
                self.assertIn("docker compose down failed", stderr_buf.getvalue())
                run_doc = json.loads((out_dir / "run.json").read_text(encoding="utf-8"))
                scale_inputs.validate_run(run_doc)
                self.assertEqual(run_doc["outcome"], "failed")
                self.assertEqual(run_doc["exit_code"], 3)
                self.assertEqual(run_doc["intentional_failures"], 4)
                self.assertNotIn("\n", run_doc["reason"])
                self.assertNotIn("secret-down-tok-999", run_doc["reason"])
                self.assertIn(expected_reason_fragment, run_doc["reason"])
                self.assertIn("teardown", run_doc["reason"].lower())

        # Pre-start refusal must not create out_dir or write run.json.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            repo = self._make_fake_repo(tmp_dir / "repo")
            refused_out = tmp_dir / "never-created-out"
            cfg_refused = run_scale.RunnerConfig(
                journey="smoke",
                head=SAMPLE_HEAD,
                out_dir=refused_out,
                run_id="smoke-prestart-refused",
                put_lock_file=tmp_dir / "missing-lock",
                lock_file=tmp_dir / "runner-refused.lock",
                skip_probes=True,
                repo_root=repo,
            )
            with mock.patch.dict(os.environ, {"DOCKER_CONTEXT": "remote-prod"}):
                rc_ref = run_scale.ScaleRunner(
                    cfg_refused,
                    exec_fn=lambda _argv, **_kw: run_scale.CmdResult(0),
                    sampler_factory=_StubSampler,
                    install_signals=False,
                ).run()
            self.assertEqual(rc_ref, 3)
            self.assertFalse(refused_out.exists())

        # Multi-line/unbounded failure reasons are collapsed and bounded in run.json.
        bounded = run_scale._sanitize_run_reason(
            "line 1\nAuthorization: Bearer tok-secret-123\n" + ("x" * 600)
        )
        self.assertNotIn("\n", bounded)
        self.assertNotIn("tok-secret-123", bounded)
        self.assertLessEqual(len(bounded), 500)
        self.assertTrue(bounded.endswith("..."))

    def test_alk_runner_processes_script_ignores_self_and_counts_children(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = pathlib.Path(tmp)
            script = drain_config._alk_runner_processes_script(str(proc_root))
            # Fake /proc entry mirroring python3 -I -c "<script>" must NOT self-match.
            self_dir = proc_root / "999999"
            self_dir.mkdir()
            (self_dir / "cmdline").write_bytes(
                b"python3\x00-I\x00-c\x00" + script.encode("utf-8")
            )
            zero_res = subprocess.run(
                [sys.executable, "-I", "-c", script],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(zero_res.returncode, 0, zero_res.stderr)
            self.assertEqual(zero_res.stdout.strip(), "0")

            child1 = proc_root / "1001"
            child1.mkdir()
            (child1 / "cmdline").write_bytes(b"python3\x00/tmp/alk-runner-abc/run.py")
            child2 = proc_root / "1002"
            child2.mkdir()
            (child2 / "cmdline").write_bytes(
                b"python3\x00-m\x00fi.simulate.hosted.child_entrypoint\x00"
            )
            two_res = subprocess.run(
                [sys.executable, "-I", "-c", script],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(two_res.returncode, 0, two_res.stderr)
            self.assertEqual(two_res.stdout.strip(), "2")

    def test_fi_collector_lag_script_fails_closed_when_metric_missing(self) -> None:
        import http.server
        import threading

        tok = "scale-collector-token-test-9876543210"

        class _EmptyMetricsHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"# unrelated_metric 1\n")

            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _EmptyMetricsHandler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            script = drain_config._fi_collector_lag_script(
                f"http://127.0.0.1:{srv.server_address[1]}"
            )
            res = subprocess.run(
                [sys.executable, "-c", script],
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "FI_COLLECTOR_ADMIN_TOKEN": tok,
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res.returncode, 0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_invalid_schedule_refuses_cleanly_without_leaking_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = pathlib.Path(tmp) / "run"
            lock_file = pathlib.Path(tmp) / "scale.lock"
            cfg = run_scale.RunnerConfig(
                journey="smoke",
                head="deadbeef",
                out_dir=out_dir,
                lock_file=lock_file,
                put_lock_file=None,
                skip_probes=True,
            )
            with mock.patch.dict(os.environ, {"SCALE_HOLD_SECONDS": "not-an-int"}):
                rc = run_scale.ScaleRunner(
                    cfg,
                    exec_fn=lambda *_a, **_kw: run_scale.CmdResult(0, "", ""),
                    install_signals=False,
                ).run()
            self.assertEqual(rc, run_scale.EXIT_RUNNER_ERROR)
            # Lock must not be held after failed preconditions.
            runner2 = run_scale.ScaleRunner(
                cfg,
                exec_fn=lambda *_a, **_kw: run_scale.CmdResult(0, "", ""),
                install_signals=False,
            )
            runner2._acquire_exclusive_lock()
            runner2._release_exclusive_lock()

    def test_refuses_dangerous_project_names_existing_containers_docker_host_non_empty_out_and_lock(
        self,
    ) -> None:
        import fcntl

        for bad_proj in ("futureagi", "futureagi-e2e", "prod", "default"):
            with self.assertRaises(run_scale.RunnerRefusedError, msg=bad_proj):
                run_scale.build_compose_base_argv(
                    repo_root=REPO_ROOT, compose_project=bad_proj
                )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            repo = self._make_fake_repo(tmp_dir / "repo")

            # Existing containers in target project must be refused before compose up.
            calls: list[list[str]] = []
            cfg = run_scale.RunnerConfig(
                journey="j1",
                head=SAMPLE_HEAD,
                out_dir=tmp_dir / "out-existing",
                lock_file=tmp_dir / "runner1.lock",
                repo_root=repo,
            )
            runner = run_scale.ScaleRunner(
                cfg,
                exec_fn=lambda argv, **_kw: (
                    calls.append(list(argv)) or run_scale.CmdResult(0, "existing-cid\n")
                ),
                sampler_factory=_StubSampler,
                install_signals=False,
            )
            self.assertEqual(runner.run(), 3)
            self.assertFalse(any("up" in c for c in calls))
            self.assertFalse(any("down" in c for c in calls))

            # DOCKER_HOST set must be refused before touching docker.
            calls.clear()
            cfg_dh = run_scale.RunnerConfig(
                journey="j1",
                head=SAMPLE_HEAD,
                out_dir=tmp_dir / "out-dh",
                lock_file=tmp_dir / "runner2.lock",
                repo_root=repo,
            )
            with mock.patch.dict(
                os.environ, {"DOCKER_HOST": "tcp://remote-host:2376"}, clear=False
            ):
                runner_dh = run_scale.ScaleRunner(
                    cfg_dh,
                    exec_fn=lambda argv, **_kw: (
                        calls.append(list(argv)) or run_scale.CmdResult(0)
                    ),
                    sampler_factory=_StubSampler,
                    install_signals=False,
                )
                self.assertEqual(runner_dh.run(), 3)
            self.assertEqual(calls, [])

            # Safe subprocess env strips secrets, COMPOSE_PROFILES, and DOCKER_HOST.
            synth_openai = "sk-" + "live-" + "secret000000000000"
            synth_jwt = "eyJ" + "0.real.jwt"
            filtered = run_scale.build_safe_subprocess_env(
                {
                    "PATH": "/usr/bin",
                    "HOME": "/tmp",
                    "SCALE_HOLD_SECONDS": "120",
                    "OPENAI_API_KEY": synth_openai,
                    "DAYTONA_API_KEY": "dtn-live",
                    "EE_LICENSE_KEY": synth_jwt,
                    "COMPOSE_PROFILES": "workers",
                    "DOCKER_HOST": "tcp://remote:2376",
                }
            )
            self.assertEqual(
                filtered,
                {"PATH": "/usr/bin", "HOME": "/tmp", "SCALE_HOLD_SECONDS": "120"},
            )

            # Non-empty --out must be refused before touching docker.
            non_empty = tmp_dir / "out-stale"
            non_empty.mkdir()
            (non_empty / "run.json").write_text("{}", encoding="utf-8")
            cfg_out = run_scale.RunnerConfig(
                journey="j1",
                head=SAMPLE_HEAD,
                out_dir=non_empty,
                lock_file=tmp_dir / "runner3.lock",
                repo_root=repo,
            )
            runner_out = run_scale.ScaleRunner(
                cfg_out,
                exec_fn=lambda argv, **_kw: (
                    calls.append(list(argv)) or run_scale.CmdResult(0)
                ),
                sampler_factory=_StubSampler,
                install_signals=False,
            )
            self.assertEqual(runner_out.run(), 3)
            self.assertEqual(calls, [])

            # Exclusive lock held by another process/fd must refuse concurrent run.
            lock_path = tmp_dir / "shared.lock"
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                cfg_lock = run_scale.RunnerConfig(
                    journey="j1",
                    head=SAMPLE_HEAD,
                    out_dir=tmp_dir / "out-lock",
                    lock_file=lock_path,
                    repo_root=repo,
                )
                runner_lock = run_scale.ScaleRunner(
                    cfg_lock,
                    exec_fn=lambda argv, **_kw: (
                        calls.append(list(argv)) or run_scale.CmdResult(0)
                    ),
                    sampler_factory=_StubSampler,
                    install_signals=False,
                )
                self.assertEqual(runner_lock.run(), 3)
                self.assertEqual(calls, [])
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def test_failed_down_exits_3_with_no_completed_run_json_and_teardown_survives_signal(
        self,
    ) -> None:
        import signal

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            repo = self._make_fake_repo(tmp_dir / "repo")
            out_dir = tmp_dir / "out"
            calls: list[list[str]] = []
            up_called = [False]
            cfg = run_scale.RunnerConfig(
                journey="j1",
                head=SAMPLE_HEAD,
                out_dir=out_dir,
                run_id="j1-down-fail",
                lock_file=tmp_dir / "runner.lock",
                skip_probes=True,
                repo_root=repo,
            )

            def fake_exec(argv: list[str], **_kw: Any) -> run_scale.CmdResult:
                calls.append(list(argv))
                cmd = list(argv)
                if "up" in cmd and "--wait" in cmd:
                    up_called[0] = True
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "ps"] and "-q" in cmd:
                    return run_scale.CmdResult(
                        0, "cid-backend\n" if up_called[0] else ""
                    )
                if "compose" in cmd and "ps" in cmd and "-q" in cmd:
                    return run_scale.CmdResult(0, f"cid-{cmd[-1]}\n")
                if cmd[:3] == ["docker", "image", "inspect"]:
                    return run_scale.CmdResult(0, "sha256:runner1\n")
                if cmd[:2] == ["docker", "inspect"]:
                    if "--format" in cmd and "{{json .Config.Env}}" in cmd:
                        return run_scale.CmdResult(
                            0, json.dumps(["AGENTCC_INTERNAL_API_KEY=local"])
                        )
                    return run_scale.CmdResult(0, "backend=sha256:backend1\n")
                if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                    "seed-manifest.json"
                ):
                    pathlib.Path(cmd[-1]).write_text(
                        json.dumps(
                            {
                                "org_ids": [SAMPLE_ORG_ID],
                                "orgs": [{"organization_id": SAMPLE_ORG_ID}],
                            }
                        ),
                        encoding="utf-8",
                    )
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "cp"] and cmd[-1].endswith(
                    "storage-state.json"
                ):
                    pathlib.Path(cmd[-1]).write_text("{}", encoding="utf-8")
                    return run_scale.CmdResult(0)
                if cmd[:2] == ["docker", "run"] and any(
                    "j1_sandbox_queuing.py" in a for a in cmd
                ):
                    (out_dir / "load.json").write_text(
                        json.dumps({"schema": "scale-load/1"}), encoding="utf-8"
                    )
                    return run_scale.CmdResult(0)
                if len(cmd) >= 3 and cmd[2] == "drain":
                    out_idx = cmd.index("--out") + 1
                    pathlib.Path(cmd[out_idx]).write_text(
                        json.dumps(
                            {
                                "schema": "scale-drain/1",
                                "journey": "j1",
                                "in_flight": 0,
                                "failed_count": 0,
                                "reaped_count": 0,
                                "total_terminal": 5,
                                "drain_seconds": 1.0,
                                "details": {
                                    "checks": [],
                                    "infra": [],
                                    "timed_out": False,
                                },
                            }
                        ),
                        encoding="utf-8",
                    )
                    return run_scale.CmdResult(0)
                if cmd[:3] == ["docker", "rm", "-f"]:
                    # A first SIGTERM during normal teardown must NOT abort compose down.
                    os.kill(os.getpid(), signal.SIGTERM)
                    return run_scale.CmdResult(0)
                if "down" in cmd and "-v" in cmd:
                    return run_scale.CmdResult(1, "", "network still in use")
                return run_scale.CmdResult(0)

            runner = run_scale.ScaleRunner(
                cfg,
                exec_fn=fake_exec,
                sampler_factory=_StubSampler,
                install_signals=True,
            )
            rc = runner.run()
            self.assertEqual(rc, 3)
            self.assertTrue(any("down" in c and "-v" in c for c in calls))
            run_doc = json.loads((out_dir / "run.json").read_text(encoding="utf-8"))
            scale_inputs.validate_run(run_doc)
            self.assertEqual(run_doc["outcome"], "failed")
            self.assertEqual(run_doc["exit_code"], 3)
            self.assertIn("teardown failed", run_doc["reason"])
            self.assertTrue((out_dir / "diagnostics" / "teardown-error.txt").is_file())

        if hasattr(signal, "SIGHUP"):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = pathlib.Path(tmp)
                repo = self._make_fake_repo(tmp_dir / "repo")
                out_dir = tmp_dir / "out-hup"
                hup_calls: list[list[str]] = []
                cfg_hup = run_scale.RunnerConfig(
                    journey="j1",
                    head=SAMPLE_HEAD,
                    out_dir=out_dir,
                    lock_file=tmp_dir / "runner-hup.lock",
                    skip_probes=True,
                    repo_root=repo,
                )

                def hup_exec(argv: list[str], **_kw: Any) -> run_scale.CmdResult:
                    hup_calls.append(list(argv))
                    cmd = list(argv)
                    if cmd[:2] == ["docker", "ps"] and "-q" in cmd:
                        return run_scale.CmdResult(0, "")
                    if "up" in cmd and "--wait" in cmd:
                        os.kill(os.getpid(), signal.SIGHUP)
                    return run_scale.CmdResult(0)

                runner_hup = run_scale.ScaleRunner(
                    cfg_hup,
                    exec_fn=hup_exec,
                    sampler_factory=_StubSampler,
                    install_signals=True,
                )
                self.assertEqual(runner_hup.run(), 75)
                self.assertTrue(any("down" in c and "-v" in c for c in hup_calls))

    def test_unmeasured_resources_redacted_diagnostics_and_build_assets(self) -> None:
        # Sampler must fail closed when docker returns no containers, psql fails, or /proc is missing.
        with tempfile.TemporaryDirectory() as tmp:
            sampler = resources.ResourceSampler(
                compose_project="futureagi-scale-j1",
                pg_container="pg-1",
                runner=lambda argv, _t: (
                    (0, "") if argv[:2] == ["docker", "ps"] else (1, "")
                ),
                proc_root=pathlib.Path(tmp) / "missing-proc",
                clock=lambda: 1.0,
            )
            with self.assertRaises(RuntimeError) as caught:
                sampler.stop(final_sample=True)
            msg = str(caught.exception)
            self.assertIn("docker container inspect", msg)
            self.assertIn("postgres pg_stat_activity", msg)
            self.assertIn("host /proc metrics", msg)

            # Runner must redact secrets from captured diagnostics.
            diag_out = pathlib.Path(tmp) / "diag-out"
            synth_sk = "sk-" + "proj-" + "abcdefghijklmnopqrstuvwxyz"
            synth_jwt_hdr = "eyJ" + "hbGciOiJSUzI1NiJ9"
            synth_jwt_full = (
                synth_jwt_hdr
                + "."
                + "eyJzdWIiOiIxMjM0NTY3ODkwIn0"
                + "."
                + "sig_1234567890123"
            )
            fake_secret_logs = (
                "Authorization: Bearer top-secret-token-value\n"
                "X-Api-Key: fi_scale_secret123\n"
                f"OPENAI_API_KEY={synth_sk}\n"
                f"jwt={synth_jwt_full}\n"
            )
            run_scale.capture_diagnostics(
                exec_fn=lambda argv, **_kw: run_scale.CmdResult(
                    0, fake_secret_logs if "logs" in argv else "backend Up\n"
                ),
                compose_base=["docker", "compose"],
                out_dir=diag_out,
                reason="failed with Bearer secret-reason-token-value",
            )
            saved_logs = (diag_out / "diagnostics" / "compose-logs-tail.txt").read_text(
                encoding="utf-8"
            )
            saved_reason = (diag_out / "diagnostics" / "reason.txt").read_text(
                encoding="utf-8"
            )
            for leaked in (
                "top-secret-token-value",
                "fi_scale_secret123",
                synth_sk,
                synth_jwt_hdr,
                "secret-reason-token-value",
            ):
                self.assertNotIn(leaked, saved_logs)
                self.assertNotIn(leaked, saved_reason)

        # Runner image build script, digest pins, and geventhttpclient <2.4.0 pin.
        build_sh = REPO_ROOT / "load" / "scale_runner" / "build-images.sh"
        self.assertTrue(build_sh.is_file())
        self.assertTrue(os.access(build_sh, os.X_OK))
        build_text = build_sh.read_text(encoding="utf-8")
        self.assertIn("e2e-local", build_text)
        self.assertIn("futureagi-scale-locust:", build_text)
        self.assertIn("futureagi-scale-probe:", build_text)

        locust_df = (
            REPO_ROOT / "load" / "scale_runner" / "Dockerfile.locust"
        ).read_text(encoding="utf-8")
        probe_df = (REPO_ROOT / "load" / "scale_probes" / "Dockerfile.probe").read_text(
            encoding="utf-8"
        )
        self.assertRegex(locust_df, r"FROM python:3\.12-slim@sha256:[0-9a-f]{64}")
        self.assertRegex(
            probe_df,
            r"FROM mcr\.microsoft\.com/playwright:v1\.52\.0-noble@sha256:[0-9a-f]{64}",
        )
        reqs = (REPO_ROOT / "load" / "scale_runner" / "requirements.txt").read_text(
            encoding="utf-8"
        )
        self.assertRegex(reqs, r"geventhttpclient==2\.3\.\d+")

    def test_seed_adapter_bootstrap_works_from_tmp_and_requires_scale_stack_flag(
        self,
    ) -> None:
        # seed_adapter copied to /tmp/<name>.py (only 2 parents on Linux) must not raise IndexError.
        self.assertIsNone(
            seed_adapter._resolve_django_backend_dir(
                script_path=pathlib.Path("/scale-tmp/scale_seed_adapter.py"),
                container_backend=pathlib.Path("/nonexistent-scale-backend"),
            )
        )
        tmp_copy = pathlib.Path(f"/tmp/scale_seed_adapter_tmp_{os.getpid()}.py")
        tmp_copy.write_text(
            (REPO_ROOT / "load" / "scale_runner" / "seed_adapter.py").read_text(
                encoding="utf-8"
            ),
            encoding="utf-8",
        )
        try:
            with tempfile.TemporaryDirectory() as fake_pkg_dir:
                (pathlib.Path(fake_pkg_dir) / "django.py").write_text(
                    "called = False\ndef setup():\n    global called\n    called = True\n",
                    encoding="utf-8",
                )
                probe_code = (
                    "import importlib.util, sys\n"
                    f"spec = importlib.util.spec_from_file_location('sa', {str(tmp_copy)!r})\n"
                    "mod = importlib.util.module_from_spec(spec)\n"
                    "spec.loader.exec_module(mod)\n"
                    "mod._bootstrap_django()\n"
                    "import django\n"
                    "assert django.called is True\n"
                )
                proc = subprocess.run(
                    [sys.executable, "-c", probe_code],
                    env={
                        "PATH": os.environ.get("PATH", ""),
                        "PYTHONPATH": fake_pkg_dir,
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
        finally:
            tmp_copy.unlink(missing_ok=True)

        # reset_synthetic_orgs and seed_all refuse unless FUTURE_AGI_SCALE_STACK=1.
        for bad_val in (None, "", "0", "true"):
            env_patch = (
                {"FUTURE_AGI_SCALE_STACK": bad_val} if bad_val is not None else {}
            )
            with mock.patch.dict(os.environ, env_patch, clear=True):
                with self.assertRaises(RuntimeError):
                    seed_adapter.reset_synthetic_orgs()
                with self.assertRaises(RuntimeError):
                    seed_adapter.seed_all(
                        journey="smoke",
                        num_orgs=1,
                        seed=42,
                        manifest_out=pathlib.Path("/tmp/unused-manifest.json"),
                        storage_state_out=None,
                        frontend_origin="http://frontend:8080",
                    )

    def test_preflight_clears_python_base_env_and_locust_dockerfile_blanks_it(
        self,
    ) -> None:
        # Gateway egress preflight in locust image must blank GPG_KEY & PYTHON_GET_PIP_URL.
        locust_df = (
            REPO_ROOT / "load" / "scale_runner" / "Dockerfile.locust"
        ).read_text(encoding="utf-8")
        self.assertIn('GPG_KEY=""', locust_df)
        self.assertIn('PYTHON_GET_PIP_URL=""', locust_df)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            repo = self._make_fake_repo(tmp_dir / "repo")
            cfg = run_scale.RunnerConfig(
                journey="smoke",
                head=SAMPLE_HEAD,
                out_dir=tmp_dir / "out",
                lock_file=tmp_dir / "lock",
                repo_root=repo,
            )
            seen_run_argvs: list[list[str]] = []

            def fake_exec(argv: list[str], **_kw: Any) -> run_scale.CmdResult:
                cmd = list(argv)
                if "ps" in cmd and "-q" in cmd:
                    return run_scale.CmdResult(0, f"cid-{cmd[-1]}\n")
                if cmd[:2] == ["docker", "inspect"]:
                    return run_scale.CmdResult(
                        0, json.dumps(["AGENTCC_INTERNAL_API_KEY=scale-internal-key"])
                    )
                if cmd[:2] == ["docker", "run"]:
                    seen_run_argvs.append(cmd)
                    return run_scale.CmdResult(0, '{"ok": true}\n')
                return run_scale.CmdResult(0)

            runner = run_scale.ScaleRunner(
                cfg,
                exec_fn=fake_exec,
                sampler_factory=_StubSampler,
                install_signals=False,
            )
            runner.compose_base = ["docker", "compose", "-p", "futureagi-scale-smoke"]
            runner._run_preflights()
            self.assertEqual(len(seen_run_argvs), 1)
            gw_cmd = seen_run_argvs[0]
            self.assertIn("GPG_KEY=", gw_cmd)
            self.assertIn("PYTHON_GET_PIP_URL=", gw_cmd)

    def test_compose_up_uses_1200s_timeout_and_saves_redacted_up_error(self) -> None:
        # up --wait gets a 1200s wait timeout (+30s subprocess grace) and persists redacted output.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            repo = self._make_fake_repo(tmp_dir / "repo")
            out_dir = tmp_dir / "out-up-fail"
            cfg = run_scale.RunnerConfig(
                journey="smoke",
                head=SAMPLE_HEAD,
                out_dir=out_dir,
                lock_file=tmp_dir / "lock",
                repo_root=repo,
            )
            seen_up_timeouts: list[float | None] = []
            seen_up_cmds: list[list[str]] = []
            synth_secret = "sk-" + "proj-" + ("Z" * 28)

            def fail_up_exec(
                argv: list[str], *, timeout: float | None = None, **_kw: Any
            ) -> run_scale.CmdResult:
                cmd = list(argv)
                if "up" in cmd and "--wait" in cmd:
                    seen_up_timeouts.append(timeout)
                    seen_up_cmds.append(cmd)
                    return run_scale.CmdResult(
                        1,
                        stdout="",
                        stderr=(
                            f"OPENAI_API_KEY={synth_secret}\n"
                            "dependency failed to start: container backend is unhealthy\n"
                        ),
                    )
                return run_scale.CmdResult(0, "")

            runner = run_scale.ScaleRunner(
                cfg,
                exec_fn=fail_up_exec,
                sampler_factory=_StubSampler,
                install_signals=False,
            )
            self.assertEqual(runner.run(), 3)
            self.assertEqual(seen_up_timeouts, [1230.0])
            self.assertIn("--wait-timeout", seen_up_cmds[0])
            self.assertIn("1200", seen_up_cmds[0])
            up_err_file = out_dir / "diagnostics" / "compose-up-error.txt"
            self.assertTrue(up_err_file.is_file())
            up_err_text = up_err_file.read_text(encoding="utf-8")
            self.assertIn("container backend is unhealthy", up_err_text)
            self.assertNotIn(synth_secret, up_err_text)
            reason_text = (out_dir / "diagnostics" / "reason.txt").read_text(
                encoding="utf-8"
            )
            self.assertIn("container backend is unhealthy", reason_text)
            self.assertNotIn(synth_secret, reason_text)

    def test_refuses_remote_docker_context_and_sampler_uses_clean_env(self) -> None:
        # Non-empty DOCKER_CONTEXT and remote active Docker context are refused,
        # and resources._default_run_cmd uses a clean allowlisted environment.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            repo = self._make_fake_repo(tmp_dir / "repo")
            calls: list[list[str]] = []
            cfg_ctx_env = run_scale.RunnerConfig(
                journey="smoke",
                head=SAMPLE_HEAD,
                out_dir=tmp_dir / "out-ctx-env",
                lock_file=tmp_dir / "lock1",
                repo_root=repo,
            )
            with mock.patch.dict(
                os.environ, {"DOCKER_CONTEXT": "remote-prod"}, clear=False
            ):
                runner_env = run_scale.ScaleRunner(
                    cfg_ctx_env,
                    exec_fn=lambda argv, **_kw: (
                        calls.append(list(argv)) or run_scale.CmdResult(0)
                    ),
                    sampler_factory=_StubSampler,
                    install_signals=False,
                )
                self.assertEqual(runner_env.run(), 3)
            self.assertEqual(calls, [])

            calls.clear()
            cfg_remote = run_scale.RunnerConfig(
                journey="smoke",
                head=SAMPLE_HEAD,
                out_dir=tmp_dir / "out-ctx-remote",
                lock_file=tmp_dir / "lock2",
                repo_root=repo,
            )

            def remote_ctx_exec(argv: list[str], **_kw: Any) -> run_scale.CmdResult:
                cmd = list(argv)
                calls.append(cmd)
                if cmd[:3] == ["docker", "context", "inspect"]:
                    return run_scale.CmdResult(0, "ssh://prod-host\n")
                return run_scale.CmdResult(0, "")

            with mock.patch.dict(os.environ, {"DOCKER_CONTEXT": ""}, clear=False):
                runner_remote = run_scale.ScaleRunner(
                    cfg_remote,
                    exec_fn=remote_ctx_exec,
                    sampler_factory=_StubSampler,
                    install_signals=False,
                )
                self.assertEqual(runner_remote.run(), 3)
            self.assertFalse(any("up" in c for c in calls))

        captured_env: dict[str, Any] = {}

        def fake_subproc_run(
            argv: list[str], **kwargs: Any
        ) -> subprocess.CompletedProcess[str]:
            captured_env["env"] = kwargs.get("env")
            return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

        with (
            mock.patch.dict(
                os.environ,
                {
                    "PATH": "/usr/bin",
                    "HOME": "/tmp",
                    "DOCKER_CONTEXT": "remote-prod",
                    "DOCKER_HOST": "tcp://remote:2376",
                    "OPENAI_API_KEY": "sk-proj-secret",
                },
                clear=True,
            ),
            mock.patch.object(
                resources.subprocess, "run", side_effect=fake_subproc_run
            ),
        ):
            rc, out = resources._default_run_cmd(["docker", "ps"])
            self.assertEqual((rc, out), (0, "ok\n"))
        self.assertIsInstance(captured_env["env"], dict)
        self.assertNotIn("DOCKER_CONTEXT", captured_env["env"])
        self.assertNotIn("DOCKER_HOST", captured_env["env"])
        self.assertNotIn("OPENAI_API_KEY", captured_env["env"])
        self.assertEqual(captured_env["env"].get("PATH"), "/usr/bin")

    def test_stopped_worker_fails_sampler_while_exited_init_job_passes(self) -> None:
        # parse_docker_inspect_containers records status/exit_code; dead worker fails stop().
        inspect_running = json.dumps(
            [
                {
                    "Id": "cid-init",
                    "Name": "/proj-scale-preflight-1",
                    "Config": {
                        "Labels": {"com.docker.compose.service": "scale-preflight"}
                    },
                    "State": {
                        "Status": "exited",
                        "Running": False,
                        "ExitCode": 0,
                        "OOMKilled": False,
                        "Pid": 0,
                    },
                    "RestartCount": 0,
                    "HostConfig": {"Memory": 0},
                },
                {
                    "Id": "cid-worker",
                    "Name": "/proj-worker-simulation-runner-1",
                    "Config": {
                        "Labels": {
                            "com.docker.compose.service": "worker-simulation-runner"
                        }
                    },
                    "State": {
                        "Status": "running",
                        "Running": True,
                        "ExitCode": 0,
                        "OOMKilled": False,
                        "Pid": 0,
                    },
                    "RestartCount": 0,
                    "HostConfig": {"Memory": 0},
                },
            ]
        )
        inspect_crashed = json.dumps(
            [
                {
                    "Id": "cid-init",
                    "Name": "/proj-scale-preflight-1",
                    "Config": {
                        "Labels": {"com.docker.compose.service": "scale-preflight"}
                    },
                    "State": {
                        "Status": "exited",
                        "Running": False,
                        "ExitCode": 0,
                        "OOMKilled": False,
                        "Pid": 0,
                    },
                    "RestartCount": 0,
                    "HostConfig": {"Memory": 0},
                },
                {
                    "Id": "cid-worker",
                    "Name": "/proj-worker-simulation-runner-1",
                    "Config": {
                        "Labels": {
                            "com.docker.compose.service": "worker-simulation-runner"
                        }
                    },
                    "State": {
                        "Status": "exited",
                        "Running": False,
                        "ExitCode": 1,
                        "OOMKilled": False,
                        "Pid": 0,
                    },
                    "RestartCount": 0,
                    "HostConfig": {"Memory": 0},
                },
            ]
        )
        parsed = resources.parse_docker_inspect_containers(inspect_crashed)
        by_name = {c["name"]: c for c in parsed}
        self.assertEqual(by_name["worker-simulation-runner"]["status"], "exited")
        self.assertEqual(by_name["worker-simulation-runner"]["exit_code"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            proc_root = pathlib.Path(tmp) / "proc"
            proc_root.mkdir()
            (proc_root / "vmstat").write_text("oom_kill 0\n", encoding="utf-8")
            (proc_root / "meminfo").write_text(
                "MemTotal:       33554432 kB\nMemAvailable:   25165824 kB\n",
                encoding="utf-8",
            )
            (proc_root / "stat").write_text(
                "\n".join(f"cpu{i} 100 0 100 800 0 0 0 0" for i in range(6)) + "\n",
                encoding="utf-8",
            )

            # Healthy run: one-off scale-preflight exited 0, long-running worker still running -> PASS.
            def ok_runner(argv: list[str], _t: float) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid-init\ncid-worker\n"
                if argv[:2] == ["docker", "inspect"]:
                    return 0, inspect_running
                if "psql" in argv:
                    return 0, "5,1\n"
                return 0, ""

            ok_sampler = resources.ResourceSampler(
                compose_project="futureagi-scale-smoke",
                pg_container="pg",
                runner=ok_runner,
                proc_root=proc_root,
                clock=lambda: 10.0,
                final_read_retries=0,
            )
            ok_sampler.sample_once()
            ok_doc = ok_sampler.stop(require_reads=True)
            scale_inputs.validate_resources(ok_doc)

            # Crashed worker (exit 1, restart_count=0, oom_killed=False) -> FAIL stop().
            calls = [0]

            def crash_runner(argv: list[str], _t: float) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, "cid-init\ncid-worker\n"
                if argv[:2] == ["docker", "inspect"]:
                    calls[0] += 1
                    return 0, (inspect_running if calls[0] == 1 else inspect_crashed)
                if "psql" in argv:
                    return 0, "5,1\n"
                return 0, ""

            crash_sampler = resources.ResourceSampler(
                compose_project="futureagi-scale-smoke",
                pg_container="pg",
                runner=crash_runner,
                proc_root=proc_root,
                clock=lambda: 10.0,
                final_read_retries=0,
            )
            crash_sampler.sample_once()
            with self.assertRaises(resources.ResourceCoverageError) as ctx:
                crash_sampler.stop(require_reads=True)
            self.assertIn("worker-simulation-runner", str(ctx.exception))
            c_map = {c["name"]: c for c in ctx.exception.resources["containers"]}
            self.assertEqual(c_map["worker-simulation-runner"]["status"], "exited")
            self.assertEqual(c_map["worker-simulation-runner"]["exit_code"], 1)

            # Long-running worker that vanishes from subsequent non-empty snapshots must be marked missing and fail stop().
            vanish_calls = [0]
            inspect_only_init = json.dumps(
                [
                    {
                        "Id": "cid-init",
                        "Name": "/proj-scale-preflight-1",
                        "Config": {
                            "Labels": {"com.docker.compose.service": "scale-preflight"}
                        },
                        "State": {
                            "Status": "exited",
                            "Running": False,
                            "ExitCode": 0,
                            "OOMKilled": False,
                            "Pid": 0,
                        },
                        "RestartCount": 0,
                        "HostConfig": {"Memory": 0},
                    }
                ]
            )

            def vanish_runner(argv: list[str], _t: float) -> tuple[int, str]:
                if argv[:2] == ["docker", "ps"]:
                    return 0, (
                        "cid-init\ncid-worker\n"
                        if vanish_calls[0] == 0
                        else "cid-init\n"
                    )
                if argv[:2] == ["docker", "inspect"]:
                    vanish_calls[0] += 1
                    return 0, (
                        inspect_running if vanish_calls[0] == 1 else inspect_only_init
                    )
                if "psql" in argv:
                    return 0, "5,1\n"
                return 0, ""

            vanish_sampler = resources.ResourceSampler(
                compose_project="futureagi-scale-smoke",
                pg_container="pg",
                runner=vanish_runner,
                proc_root=proc_root,
                clock=lambda: 10.0,
                final_read_retries=0,
            )
            vanish_sampler.sample_once()
            with self.assertRaises(resources.ResourceCoverageError) as vctx:
                vanish_sampler.stop(require_reads=True)
            self.assertIn("worker-simulation-runner", str(vctx.exception))
            v_map = {c["name"]: c for c in vctx.exception.resources["containers"]}
            self.assertEqual(v_map["worker-simulation-runner"]["status"], "missing")

    def test_fi_collector_lag_fails_on_dead_or_lost_rows_and_kafka_handles_empty_partition(
        self,
    ) -> None:
        import http.server

        # dead_lettered > 0 or lost > 0 must exit non-zero (never look like 0 lag).
        tok = "scale-collector-token-test-dead-lost"
        for body in (
            (
                b"fi_collector_writer_rows_accepted_total 10\n"
                b"fi_collector_writer_rows_inserted_total 7\n"
                b"fi_collector_writer_rows_dead_lettered_total 3\n"
            ),
            (
                b"fi_collector_writer_rows_accepted_total 10\n"
                b"fi_collector_writer_rows_inserted_total 8\n"
                b"fi_collector_writer_rows_lost_total 2\n"
            ),
            (
                b"fi_collector_writer_rows_accepted_total 10\n"
                b"fi_collector_writer_rows_inserted_total 10\n"
                b"fi_collector_writer_rows_lost_total NaN\n"
            ),
            (
                b"fi_collector_writer_rows_accepted_total 10\n"
                b"fi_collector_writer_rows_inserted_total 10\n"
                b"fi_collector_writer_rows_dead_lettered_total -1\n"
            ),
        ):
            payload = body

            class _DropHandler(http.server.BaseHTTPRequestHandler):
                response_body: ClassVar[bytes] = payload

                def do_GET(self) -> None:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(self.response_body)

                def log_message(self, _fmt: str, *_args: Any) -> None:
                    return

            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DropHandler)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                script = drain_config._fi_collector_lag_script(
                    f"http://127.0.0.1:{srv.server_address[1]}"
                )
                proc = subprocess.run(
                    [sys.executable, "-c", script],
                    env={
                        "PATH": os.environ.get("PATH", ""),
                        "FI_COLLECTOR_ADMIN_TOKEN": tok,
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(proc.returncode, 0, payload.decode())
            finally:
                srv.shutdown()
                srv.server_close()

        # Nonexistent error-feed consumer check is absent; empty Kafka partition (- 0 -) reads 0
        # while unread non-empty partition (- 5 -) still exits non-zero.
        sets = drain_config.load_finished_sets()
        self.assertNotIn("kafka_lag_error_feed_trace_available", sets["infra"])
        self.assertEqual(
            drain_config.required_infra_for_journey("j4", sets),
            ["kafka_lag_observed_attributes"],
        )
        kafka_sh = drain_config._kafka_lag_shell(
            "property-catalog-kafka:9092",
            "futureagi.observed-attributes.consumer.v1",
            "futureagi.observed-attributes.v1",
        )
        awk_part = kafka_sh.split("awk ", 1)[1]
        proc_empty_part = subprocess.run(
            [
                "sh",
                "-c",
                f"printf 'g futureagi.observed-attributes.v1 0 - 0 -\\n' | awk {awk_part}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_empty_part.returncode, 0, proc_empty_part.stderr)
        self.assertEqual(proc_empty_part.stdout.strip(), "0")

        proc_unread_nonempty = subprocess.run(
            [
                "sh",
                "-c",
                f"printf 'g futureagi.observed-attributes.v1 0 - 5 -\\n' | awk {awk_part}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc_unread_nonempty.returncode, 0)


class TestEndToEndContractWithScaleCheck(unittest.TestCase):
    def test_every_journey_generated_bundle_passes_scale_check_exit_0(self) -> None:
        routes = json.loads(
            (REPO_ROOT / "load" / "scale_probes" / "routes.json").read_text(
                encoding="utf-8"
            )
        )
        for journey in common.JOURNEYS:
            with tempfile.TemporaryDirectory() as tmp:
                run_dir = pathlib.Path(tmp) / journey
                run_dir.mkdir()
                sched = common.PhaseSchedule(common.JOURNEY_SPECS[journey])
                collector = common.MetricsCollector(
                    journey,
                    include_burst=sched.burst_seconds > 0,
                    schedule=sched,
                )
                for phase in (
                    ("hold", "burst") if sched.burst_seconds > 0 else ("hold",)
                ):
                    cls = (
                        "read"
                        if journey in ("j5", "smoke")
                        else "span_ingest"
                        if journey == "j6"
                        else "write"
                    )
                    for i in range(25):
                        collector.record_request(
                            name=f"{journey}_primary",
                            request_class=cls,
                            elapsed_ms=40.0 + i,
                            phase=phase,
                        )
                        if journey == "j6":
                            collector.record_series(
                                "gateway_overhead_ms", 50.0 + i, phase=phase
                            )
                        elif journey == "j7":
                            collector.record_series(
                                "relay_overhead_ms", 45.0 + i, phase=phase
                            )
                if journey == "j4":
                    for i in range(25):
                        collector.record_fairness("quiet", 100.0 + i)
                        collector.record_fairness("normal", 130.0 + i)

                collector.write_outputs(run_dir / "load.json")

                cfg = drain_config.build_drain_config(
                    journey,
                    [SAMPLE_ORG_ID],
                    pg_container="scale-pg",
                    backend_container="scale-backend",
                    kafka_container="scale-kafka",
                )
                cfg_path = pathlib.Path(tmp) / f"{journey}-drain-cfg.json"
                cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
                drain_rc = scale_check.main(
                    [
                        "drain",
                        "--journey",
                        journey,
                        "--config",
                        str(cfg_path),
                        "--out",
                        str(run_dir / "drain.json"),
                    ],
                    runner=lambda argv: (
                        "100\n" if "/* work.terminal." in " ".join(argv) else "0\n"
                    ),
                    opener=lambda _u: json.dumps({"count": 0}),
                    clock=lambda: 12.5,
                    sleep=lambda _s: None,
                )
                self.assertEqual(drain_rc, 0, journey)

                tracker = resources.ResourceTracker(
                    baseline_host_oom_kill=0,
                    host_ram_total_bytes=32 * 1024**3,
                )
                tracker.record_sample(
                    timestamp=1.0,
                    containers=[
                        resources.ContainerSample(
                            name="backend", memory_peak_bytes=1024**3
                        ),
                        resources.ContainerSample(
                            name="clickhouse",
                            memory_peak_bytes=1024**3,
                            memory_limit_bytes=3 * 1024**3,
                        ),
                    ],
                    host_oom_kill=0,
                    host_ram_used_bytes=10 * 1024**3,
                    pg_total_connections=60,
                    pg_active_plus_idle_in_tx=20,
                    clickhouse_pool_wait_timeouts=0,
                )
                (run_dir / "resources.json").write_text(
                    json.dumps(tracker.to_resources_dict()), encoding="utf-8"
                )

                route = (
                    routes[journey].get("fallback_route") or routes[journey]["route"]
                )
                (run_dir / "probes.json").write_text(
                    json.dumps(
                        {
                            "schema": "scale-probes/1",
                            "journey": journey,
                            "route": route,
                            "probe_count": 25 if journey != "smoke" else 2,
                            "main_content_p95_ms": 420.0,
                            "first_click_p95_ms": 35.0,
                            "page_errors": 0,
                        }
                    ),
                    encoding="utf-8",
                )

                (run_dir / "run.json").write_text(
                    json.dumps(
                        run_scale.build_run_json(
                            journey=journey,
                            run_id=f"{journey}-contract-001",
                            head=SAMPLE_HEAD,
                            implementation="python-django",
                            version=SAMPLE_HEAD,
                            outcome="completed",
                            exit_code=0,
                            intentional_failures=0,
                            phases=sched.phases_metadata(),
                        )
                    ),
                    encoding="utf-8",
                )

                check_rc = scale_check.main(
                    [
                        "check",
                        str(run_dir),
                        "--baseline-dir",
                        str(pathlib.Path(tmp) / "empty-baselines"),
                    ]
                )
                report = json.loads(
                    (run_dir / "report.json").read_text(encoding="utf-8")
                )
                self.assertEqual(
                    check_rc,
                    0,
                    f"{journey} failed gates: {[g for g in report['gates'] if g['status'] == 'fail']}",
                )
                self.assertEqual(report["verdict"], "PASS", journey)

    def test_probe_mjs_output_validates_against_python_scale_inputs(self) -> None:
        import subprocess

        script = (
            "import { buildProbesResult } from './load/scale_probes/probe.mjs';\n"
            "console.log(JSON.stringify(buildProbesResult({\n"
            "  journey: 'j1',\n"
            "  route: '/dashboard/simulate/environments',\n"
            "  mainContentMs: [120, 150, 210, 240, 290],\n"
            "  firstClickMs: [18, 22, 29, 34, 41],\n"
            "  pageErrors: 0,\n"
            "})));\n"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        probes_doc = json.loads(proc.stdout)
        scale_inputs.validate_probes(probes_doc)
        self.assertEqual(probes_doc["schema"], "scale-probes/1")
        self.assertEqual(probes_doc["probe_count"], 5)


if __name__ == "__main__":
    unittest.main()
