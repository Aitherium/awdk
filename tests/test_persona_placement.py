"""Unit tests for the automatic persona-to-device placement engine."""

from __future__ import annotations

import json
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from adk.harnesses.persona_placement import (
    DEFAULT_UNIFIED_RESERVE_GB,
    ENV_HOMES_FILE,
    DeviceNode,
    PersonaDevicePlacer,
    PersonaWorkload,
    persona_homes_path,
)


def _rtx_5090(**overrides) -> DeviceNode:
    base = dict(
        node_id="rtx-5090",
        hostname="awnix-5090",
        mesh_ip="100.64.0.31",
        arch="x86_64",
        gpu_name="NVIDIA GeForce RTX 5090",
        vram_gb=31.8,
        vram_used_gb=4.0,
        ram_gb=55.9,
        unified_memory=False,
        gpu_asleep=False,
        posture="shop",
        voice_engines=("qwen3-tts", "chatterbox-turbo", "kokoro", "piper"),
        stt_ready=True,
        tts_ready=True,
        llm_backends=("vllm", "llamacpp", "genesis"),
        latency_ms=1.2,
        max_personas=4,
        active_personas=0,
        healthy=True,
    )
    base.update(overrides)
    return DeviceNode(**base)


def _dgx_spark(**overrides) -> DeviceNode:
    base = dict(
        node_id="dgx-spark",
        hostname="spark-dgx",
        mesh_ip="100.64.0.38",
        arch="arm64",
        gpu_name="NVIDIA GB10",
        vram_gb=0.0,
        ram_gb=121.7,
        ram_used_gb=24.0,
        unified_memory=True,
        unified_reserve_gb=8.0,
        gpu_asleep=False,
        posture="shop",
        voice_engines=("qwen3-tts", "cosyvoice3", "kokoro", "piper"),
        stt_ready=True,
        tts_ready=True,
        llm_backends=("vllm", "llamacpp"),
        latency_ms=2.4,
        max_personas=6,
        active_personas=0,
        healthy=True,
    )
    base.update(overrides)
    return DeviceNode(**base)


def _ryzen_9(**overrides) -> DeviceNode:
    base = dict(
        node_id="ryzen-9",
        hostname="ryzen9-cpu",
        mesh_ip="100.64.0.46",
        arch="x86_64",
        gpu_name="",
        vram_gb=0.0,
        ram_gb=64.0,
        ram_used_gb=12.0,
        unified_memory=False,
        gpu_asleep=False,
        posture="shop",
        voice_engines=("piper", "kokoro-onnx", "supertonic-3", "pocket-tts"),
        stt_ready=True,
        tts_ready=True,
        llm_backends=("llamacpp", "bonsai"),
        latency_ms=1.5,
        max_personas=4,
        active_personas=0,
        healthy=True,
    )
    base.update(overrides)
    return DeviceNode(**base)


class TestAwnodeStatusAdapter(unittest.TestCase):
    def test_discrete_rtx5090_status_mapping(self) -> None:
        payload = {
            "status": "ok",
            "mode": "vllm",
            "genesis": True,
            "vllm": True,
            "llamacpp": True,
            "bonsai": False,
            "voice": True,
            "stt": True,
            "harness": True,
            "memory": {
                "gpu": [
                    {
                        "name": "NVIDIA GeForce RTX 5090",
                        "vram_used_mb": 4096,
                        "vram_total_mb": 32563,
                        "utilization_pct": 18.0,
                        "unified": False,
                    }
                ],
                "system": {"used_mb": 16384, "total_mb": 57241},
                "unified": False,
            },
        }
        node = PersonaDevicePlacer.from_awnode_status(
            "rtx-5090",
            "http://100.64.0.31:8090",
            payload,
            latency_ms=1.5,
        )
        self.assertEqual(node.node_id, "rtx-5090")
        self.assertEqual(node.mesh_ip, "100.64.0.31")
        self.assertEqual(node.arch, "x86_64")
        self.assertEqual(node.gpu_name, "NVIDIA GeForce RTX 5090")
        self.assertFalse(node.unified_memory)
        self.assertAlmostEqual(node.vram_gb, 32563 / 1024.0, places=2)
        self.assertAlmostEqual(node.effective_vram_free_gb, (32563 - 4096) / 1024.0, places=2)
        self.assertTrue(node.tts_ready)
        self.assertTrue(node.stt_ready)
        self.assertIn("vllm", node.llm_backends)
        self.assertIn("genesis", node.llm_backends)
        self.assertTrue(node.supports_voice_tier("clone"))
        self.assertEqual(node.max_personas, 4)

    def test_dgx_spark_gb10_unified_memory_mapping(self) -> None:
        # Mirrors exact awnode/memory_probe.py output where nvidia-smi answers [N/A].
        payload = {
            "status": "ok",
            "mode": "vllm",
            "vllm": True,
            "llamacpp": True,
            "voice": True,
            "stt": True,
            "memory": {
                "gpu": [
                    {
                        "name": "NVIDIA GB10",
                        "vram_used_mb": None,
                        "vram_total_mb": None,
                        "utilization_pct": 6.0,
                        "unified": True,
                    }
                ],
                "system": {"used_mb": 30720, "total_mb": 124621},
                "unified": True,
            },
        }
        node = PersonaDevicePlacer.from_awnode_status(
            "dgx-spark",
            "http://100.64.0.38:8094",
            payload,
            latency_ms=2.8,
        )
        self.assertTrue(node.unified_memory)
        self.assertEqual(node.arch, "arm64")
        self.assertAlmostEqual(node.ram_gb, 124621 / 1024.0, places=2)
        self.assertAlmostEqual(node.vram_gb, 124621 / 1024.0, places=2)
        self.assertEqual(node.unified_reserve_gb, DEFAULT_UNIFIED_RESERVE_GB)
        expected_free = (124621 - 30720) / 1024.0 - DEFAULT_UNIFIED_RESERVE_GB
        self.assertAlmostEqual(node.effective_vram_free_gb, expected_free, places=2)
        self.assertEqual(node.max_personas, 6)
        self.assertTrue(node.supports_voice_tier("clone"))

    def test_gpus_alias_and_cpu_only_node(self) -> None:
        cpu_payload = {
            "status": "ok",
            "mode": "bonsai",
            "bonsai": True,
            "voice": True,
            "stt": False,
            "memory": {
                "gpus": [],
                "system": {"used_mb": 6144, "total_mb": 28672},
                "unified": False,
            },
        }
        node = PersonaDevicePlacer.from_awnode_status(
            "optiplex-wsl",
            "http://100.64.0.39:8094",
            cpu_payload,
        )
        self.assertFalse(node.has_gpu)
        self.assertFalse(node.gpu_available)
        self.assertEqual(node.effective_vram_free_gb, 0.0)
        self.assertIn("bonsai", node.llm_backends)
        self.assertFalse(node.supports_voice_tier("clone"))
        self.assertTrue(node.supports_voice_tier("fast-cpu"))

    def test_fleet_host_posture_sets_gpu_asleep(self) -> None:
        payload = {
            "status": "ok",
            "mode": "vllm",
            "vllm": True,
            "voice": True,
            "fleet_host": {"posture": "gaming", "verdict": "ok"},
            "memory": {
                "gpu": [
                    {
                        "name": "NVIDIA GeForce RTX 5090",
                        "vram_used_mb": 512,
                        "vram_total_mb": 32563,
                        "unified": False,
                    }
                ],
                "system": {"used_mb": 8192, "total_mb": 57241},
                "unified": False,
            },
        }
        node = PersonaDevicePlacer.from_awnode_status("rtx-5090", "http://127.0.0.1:8090", payload)
        self.assertTrue(node.is_gpu_sleeping)
        self.assertFalse(node.gpu_available)
        self.assertEqual(node.effective_vram_free_gb, 0.0)


class TestPersonaPlacementTopology(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.homes_file = Path(self._tmp.name) / "persona-homes.json"
        self.clock = [1_700_000_000.0]
        self.placer = PersonaDevicePlacer(self.homes_file, now=lambda: self.clock[0])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parallel_spread_across_5090_spark_and_ryzen9(self) -> None:
        devices = [_rtx_5090(), _dgx_spark(), _ryzen_9()]
        aither = PersonaWorkload(
            persona_id="aither",
            needs_gpu=True,
            min_vram_gb=12.0,
            voice_tier="clone",
            priority=95,
        )
        lyra = PersonaWorkload(
            persona_id="lyra",
            needs_gpu=True,
            min_vram_gb=12.0,
            voice_tier="neural",
            priority=80,
        )
        vera = PersonaWorkload(
            persona_id="vera",
            needs_gpu=False,
            min_vram_gb=0.0,
            voice_tier="fast-cpu",
            priority=60,
        )

        d_aither = self.placer.assign(aither, devices)
        d_lyra = self.placer.assign(lyra, devices)
        d_vera = self.placer.assign(vera, devices)

        self.assertTrue(d_aither.assigned and not d_aither.degraded)
        self.assertTrue(d_lyra.assigned and not d_lyra.degraded)
        self.assertTrue(d_vera.assigned and not d_vera.degraded)

        # All 3 distinct devices must be utilized in parallel!
        chosen = {d_aither.node_id, d_lyra.node_id, d_vera.node_id}
        self.assertEqual(chosen, {"rtx-5090", "dgx-spark", "ryzen-9"})
        # CPU-only workload lands on Ryzen 9 to conserve GPUs.
        self.assertEqual(d_vera.node_id, "ryzen-9")
        # Both GPU personas split between RTX 5090 and DGX Spark.
        self.assertEqual({d_aither.node_id, d_lyra.node_id}, {"rtx-5090", "dgx-spark"})

    def test_large_vram_workload_uses_dgx_spark_unified_memory(self) -> None:
        devices = [_rtx_5090(), _dgx_spark(), _ryzen_9()]
        heavy = PersonaWorkload(
            persona_id="demiurge",
            needs_gpu=True,
            min_vram_gb=48.0,
            voice_tier="clone",
            priority=90,
        )
        dec = self.placer.assign(heavy, devices)
        self.assertTrue(dec.assigned)
        self.assertFalse(dec.degraded)
        self.assertEqual(dec.node_id, "dgx-spark")
        self.assertIn("insufficient-vram", dec.rejected_nodes["rtx-5090"])

    def test_sticky_home_affinity_prevents_thrashing(self) -> None:
        devices = [_rtx_5090(latency_ms=1.0), _dgx_spark(latency_ms=2.0), _ryzen_9()]
        aither = PersonaWorkload(
            persona_id="aither",
            needs_gpu=True,
            min_vram_gb=8.0,
            voice_tier="clone",
            priority=90,
        )
        first = self.placer.assign(aither, devices)
        self.assertEqual(first.node_id, "rtx-5090")

        # Even if RTX 5090 latency rises modestly and Spark gets faster, sticky affinity holds.
        jittered_devices = [
            _rtx_5090(latency_ms=35.0, active_personas=1),
            _dgx_spark(latency_ms=0.5, active_personas=0),
            _ryzen_9(),
        ]
        second = self.placer.assign(aither, jittered_devices)
        self.assertEqual(second.node_id, "rtx-5090")
        self.assertTrue(second.sticky_kept)
        self.assertTrue(any(r.startswith("sticky_home:") for r in second.reasons))

    def test_voice_clone_tier_placement_and_engine_preference(self) -> None:
        spark_cosy = _dgx_spark(voice_engines=("cosyvoice3", "kokoro", "piper"))
        box_5090 = _rtx_5090(voice_engines=("chatterbox-turbo", "kokoro", "piper"))
        ryzen = _ryzen_9(voice_engines=("piper", "kokoro-onnx"))

        # Preferred engine steers clone persona directly to the node serving it.
        saga = PersonaWorkload(
            persona_id="saga",
            needs_gpu=True,
            min_vram_gb=6.0,
            voice_tier="clone",
            preferred_voice_engines=("cosyvoice3",),
        )
        dec = self.placer.assign(saga, [box_5090, spark_cosy, ryzen])
        self.assertEqual(dec.node_id, "dgx-spark")
        self.assertEqual(dec.voice_engine, "cosyvoice3")
        self.assertEqual(dec.effective_voice_tier, "clone")

        # A node with only Kokoro/Piper cannot satisfy clone tier in primary pass.
        no_clone_gpu = _rtx_5090(node_id="gpu-no-clone", voice_engines=("kokoro", "piper"))
        dec_strict = self.placer.assign(
            PersonaWorkload(persona_id="iris", needs_gpu=False, voice_tier="clone"),
            [no_clone_gpu, ryzen],
            allow_fallback=False,
        )
        self.assertFalse(dec_strict.assigned)
        self.assertIsNone(dec_strict.node_id)
        self.assertEqual(dec_strict.rejected_nodes["gpu-no-clone"], "voice-tier-unsupported:clone")

    def test_strict_skip_of_unhealthy_and_gpu_asleep_nodes(self) -> None:
        sleeping_5090 = _rtx_5090(gpu_asleep=True, posture="gaming")
        dark_spark = _dgx_spark(healthy=True, posture="dark")
        offline_ryzen = _ryzen_9(healthy=False)

        aither = PersonaWorkload(
            persona_id="aither",
            needs_gpu=True,
            min_vram_gb=8.0,
            voice_tier="clone",
        )
        dec = self.placer.assign(aither, [sleeping_5090, dark_spark, offline_ryzen])
        self.assertFalse(dec.assigned)
        self.assertIsNone(dec.node_id)
        self.assertEqual(dec.rejected_nodes["rtx-5090"], "gpu-asleep")
        self.assertEqual(dec.rejected_nodes["dgx-spark"], "posture:dark")
        self.assertEqual(dec.rejected_nodes["ryzen-9"], "unhealthy")

        # Also verify train-5090, spark-only, and studio postures block GPU workloads.
        for posture in ("spark-only", "train-5090", "studio", "game"):
            dec_p = self.placer.assign(
                aither,
                [_rtx_5090(gpu_asleep=False, posture=posture)],
            )
            self.assertFalse(dec_p.assigned, f"posture={posture} must block GPU workload")
            self.assertEqual(dec_p.rejected_nodes["rtx-5090"], "gpu-asleep")

    def test_gpu_sleep_automatic_failover_5090_to_spark(self) -> None:
        personas = [
            PersonaWorkload(
                "aither", needs_gpu=True, min_vram_gb=12.0, voice_tier="clone", priority=95
            ),
            PersonaWorkload(
                "vera", needs_gpu=False, min_vram_gb=0.0, voice_tier="fast-cpu", priority=60
            ),
        ]
        # Initial placement: Aither on RTX 5090, Vera on Ryzen 9.
        plan1 = self.placer.rebalance(personas, [_rtx_5090(), _dgx_spark(), _ryzen_9()])
        self.assertEqual(plan1.assignments["aither"].node_id, "rtx-5090")
        self.assertEqual(plan1.assignments["vera"].node_id, "ryzen-9")

        # RTX 5090 enters gaming / gpu-sleep -> Aither automatically moves to DGX Spark!
        plan2 = self.placer.rebalance(
            personas,
            [_rtx_5090(gpu_asleep=True, posture="gaming"), _dgx_spark(), _ryzen_9()],
        )
        self.assertEqual(plan2.assignments["aither"].node_id, "dgx-spark")
        self.assertFalse(plan2.assignments["aither"].degraded)
        self.assertEqual(plan2.assignments["vera"].node_id, "ryzen-9")
        self.assertIn("vera", plan2.kept)
        self.assertEqual(len(plan2.migrations), 1)
        mig = plan2.migrations[0]
        self.assertEqual(mig.persona_id, "aither")
        self.assertEqual(mig.from_node_id, "rtx-5090")
        self.assertEqual(mig.to_node_id, "dgx-spark")
        self.assertEqual(mig.reason, "source-gpu-sleep")

    def test_gpu_sleep_fallback_to_ryzen9_cpu_and_recovery_on_wake(self) -> None:
        aither = PersonaWorkload(
            persona_id="aither",
            needs_gpu=True,
            min_vram_gb=12.0,
            voice_tier="clone",
            priority=95,
        )
        # Start on RTX 5090.
        self.placer.assign(aither, [_rtx_5090(), _ryzen_9()])
        self.assertEqual(self.placer.get_home("aither")["node_id"], "rtx-5090")

        # RTX 5090 enters gpu-sleep AND DGX Spark is offline -> must NOT strand Aither!
        # Falls back cleanly to Ryzen 9 CPU fast voice with explicit degraded metadata.
        plan_sleep = self.placer.rebalance(
            [aither],
            [
                _rtx_5090(gpu_asleep=True, posture="gaming"),
                _dgx_spark(healthy=False),
                _ryzen_9(),
            ],
        )
        dec_fb = plan_sleep.assignments["aither"]
        self.assertTrue(dec_fb.assigned)
        self.assertEqual(dec_fb.node_id, "ryzen-9")
        self.assertTrue(dec_fb.degraded)
        self.assertIn("gpu-unavailable-cpu-fallback", dec_fb.degraded_reason)
        self.assertIn(dec_fb.effective_voice_tier, ("neural", "fast-cpu"))
        self.assertEqual(plan_sleep.unassigned, {})
        self.assertEqual(plan_sleep.migrations[0].reason, "source-gpu-sleep")

        # When RTX 5090 wakes back up, rebalance automatically upgrades Aither off degraded CPU!
        plan_wake = self.placer.rebalance(
            [aither],
            [
                _rtx_5090(gpu_asleep=False, posture="shop"),
                _dgx_spark(healthy=False),
                _ryzen_9(),
            ],
        )
        dec_rec = plan_wake.assignments["aither"]
        self.assertTrue(dec_rec.assigned)
        self.assertEqual(dec_rec.node_id, "rtx-5090")
        self.assertFalse(dec_rec.degraded)
        self.assertEqual(dec_rec.effective_voice_tier, "clone")
        self.assertEqual(plan_wake.migrations[0].reason, "recovered-from-degraded")

    def test_rebalance_migrates_off_overloaded_node(self) -> None:
        p1 = PersonaWorkload(
            "aither", needs_gpu=True, min_vram_gb=4.0, voice_tier="neural", priority=90
        )
        p2 = PersonaWorkload(
            "atlas", needs_gpu=True, min_vram_gb=4.0, voice_tier="neural", priority=70
        )
        p3 = PersonaWorkload(
            "iris", needs_gpu=True, min_vram_gb=4.0, voice_tier="neural", priority=50
        )

        # Initially only 5090 (max_personas=2) is online, so all 3 pile onto 5090.
        only_5090 = [_rtx_5090(max_personas=2)]
        self.placer.rebalance([p1, p2, p3], only_5090)
        self.assertEqual(self.placer.get_home("aither")["node_id"], "rtx-5090")
        self.assertEqual(self.placer.get_home("iris")["node_id"], "rtx-5090")
        self.assertTrue(self.placer.get_home("iris")["degraded"])

        # DGX Spark comes online -> rebalance spreads overloaded personas onto Spark!
        plan = self.placer.rebalance(
            [p1, p2, p3], [_rtx_5090(max_personas=2), _dgx_spark(max_personas=6)]
        )
        self.assertEqual(plan.assignments["aither"].node_id, "rtx-5090")
        self.assertEqual(plan.assignments["iris"].node_id, "dgx-spark")
        self.assertFalse(plan.assignments["iris"].degraded)
        migrated_ids = {m.persona_id for m in plan.migrations}
        self.assertIn("iris", migrated_ids)

    def test_pinned_node_honored_and_fails_over_when_offline(self) -> None:
        pinned = PersonaWorkload(
            persona_id="demiurge",
            needs_gpu=True,
            min_vram_gb=8.0,
            voice_tier="clone",
            pinned_node_id="dgx-spark",
        )
        dec = self.placer.assign(pinned, [_rtx_5090(), _dgx_spark(), _ryzen_9()])
        self.assertEqual(dec.node_id, "dgx-spark")
        self.assertIn("pinned", dec.reasons)

        # If pinned node goes offline, rebalance fails over instead of stranding.
        plan = self.placer.rebalance([pinned], [_rtx_5090(), _dgx_spark(healthy=False), _ryzen_9()])
        self.assertEqual(plan.assignments["demiurge"].node_id, "rtx-5090")
        self.assertEqual(plan.migrations[0].reason, "source-node-offline")

    def test_deterministic_tie_breaking_independent_of_input_order(self) -> None:
        n1 = _rtx_5090(node_id="node-a", latency_ms=2.0)
        n2 = _rtx_5090(node_id="node-b", latency_ms=2.0)
        p = PersonaWorkload("atlas", needs_gpu=True, min_vram_gb=4.0, voice_tier="neural")

        p_fwd = PersonaDevicePlacer(Path(self._tmp.name) / "fwd.json")
        p_rev = PersonaDevicePlacer(Path(self._tmp.name) / "rev.json")
        self.assertEqual(p_fwd.assign(p, [n1, n2]).node_id, "node-a")
        self.assertEqual(p_rev.assign(p, [n2, n1]).node_id, "node-a")

    def test_atomic_persistence_env_override_and_corrupt_file_recovery(self) -> None:
        env_target = Path(self._tmp.name) / "nested" / "custom-homes.json"
        with patch.dict(os.environ, {ENV_HOMES_FILE: str(env_target)}):
            self.assertEqual(persona_homes_path(), env_target)
            placer1 = PersonaDevicePlacer(now=lambda: 12345.0)
            aither = PersonaWorkload("aither", needs_gpu=True, min_vram_gb=8.0, voice_tier="clone")
            dec = placer1.assign(aither, [_rtx_5090(), _dgx_spark(), _ryzen_9()])
            self.assertEqual(dec.node_id, "rtx-5090")
            self.assertTrue(env_target.is_file())
            # No stray temp files left behind.
            leftovers = [f for f in env_target.parent.iterdir() if f.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

            # Fresh instance reloads persisted home table from disk.
            placer2 = PersonaDevicePlacer(now=lambda: 12350.0)
            home = placer2.get_home("aither")
            self.assertIsNotNone(home)
            self.assertEqual(home["node_id"], "rtx-5090")

        # Corrupt JSON on disk fails open cleanly without crashing.
        corrupt = Path(self._tmp.name) / "corrupt.json"
        corrupt.write_text("{not valid json!!!", encoding="utf-8")
        placer_corrupt = PersonaDevicePlacer(corrupt)
        self.assertEqual(placer_corrupt.status()["summary"]["total_assigned"], 0)
        dec_ok = placer_corrupt.assign(
            PersonaWorkload("vera", needs_gpu=False, voice_tier="fast-cpu"),
            [_ryzen_9()],
        )
        self.assertTrue(dec_ok.assigned)
        parsed = json.loads(corrupt.read_text(encoding="utf-8"))
        self.assertIn("vera", parsed["assignments"])

    def test_status_snapshot_and_release(self) -> None:
        devices = [_rtx_5090(), _dgx_spark(), _ryzen_9()]
        personas = [
            PersonaWorkload(
                "aither", needs_gpu=True, min_vram_gb=12.0, voice_tier="clone", priority=90
            ),
            PersonaWorkload(
                "lyra", needs_gpu=True, min_vram_gb=12.0, voice_tier="neural", priority=80
            ),
            PersonaWorkload(
                "vera", needs_gpu=False, min_vram_gb=0.0, voice_tier="fast-cpu", priority=60
            ),
        ]
        self.placer.rebalance(personas, devices)
        snap = self.placer.status(devices)

        self.assertEqual(snap["summary"]["total_assigned"], 3)
        self.assertEqual(snap["summary"]["degraded_count"], 0)
        self.assertEqual(snap["summary"]["unassigned_count"], 0)
        self.assertEqual(snap["summary"]["healthy_devices"], 3)
        self.assertIn("rtx-5090", snap["devices"])
        self.assertIn("dgx-spark", snap["devices"])
        self.assertIn("ryzen-9", snap["devices"])
        self.assertEqual(snap["devices"]["ryzen-9"]["assigned_personas"], ["vera"])
        self.assertAlmostEqual(snap["devices"]["ryzen-9"]["utilization"], 0.25, places=3)

        self.assertTrue(self.placer.release("vera"))
        self.assertFalse(self.placer.release("vera"))
        self.assertIsNone(self.placer.get_home("vera"))

    def test_thread_safe_concurrent_assignments(self) -> None:
        devices = [_rtx_5090(max_personas=8), _dgx_spark(max_personas=8), _ryzen_9(max_personas=8)]
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                p = PersonaWorkload(
                    persona_id=f"agent-{idx}",
                    needs_gpu=(idx % 2 == 0),
                    min_vram_gb=2.0 if idx % 2 == 0 else 0.0,
                    voice_tier="neural" if idx % 2 == 0 else "fast-cpu",
                )
                dec = self.placer.assign(p, devices)
                if not dec.assigned:
                    raise AssertionError(f"agent-{idx} was not assigned")
                self.placer.status(devices)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        snap = self.placer.status(devices)
        self.assertEqual(snap["summary"]["total_assigned"], 12)
        # Disk file must be valid JSON after concurrent atomic writes.
        disk = json.loads(self.homes_file.read_text(encoding="utf-8"))
        self.assertEqual(len(disk["assignments"]), 12)

    def test_small_vram_chatterbox_turbo_and_pocket_tts_cpu_clone_fallback(self) -> None:
        # Chatterbox-Turbo (2-4 GiB VRAM) should satisfy clone tier on a 3 GiB free GPU.
        small_gpu = DeviceNode(
            node_id="rtx-3060-peer",
            gpu_name="NVIDIA GeForce RTX 3060",
            vram_gb=6.0,
            vram_used_gb=3.0,
            voice_engines=("chatterbox-turbo", "kokoro"),
            tts_ready=True,
            llm_backends=("llamacpp",),
        )
        iris = PersonaWorkload("iris", needs_gpu=False, min_vram_gb=0.0, voice_tier="clone")
        dec = self.placer.assign(iris, [small_gpu], allow_fallback=False)
        self.assertTrue(dec.assigned)
        self.assertFalse(dec.degraded)
        self.assertEqual(dec.voice_engine, "chatterbox-turbo")

        # When small GPU sleeps, clone persona falls back to Ryzen 9 CPU and prefers pocket-tts!
        plan = self.placer.rebalance(
            [iris],
            [
                DeviceNode(
                    node_id="rtx-3060-peer",
                    gpu_name="NVIDIA GeForce RTX 3060",
                    vram_gb=6.0,
                    gpu_asleep=True,
                    voice_engines=("chatterbox-turbo",),
                    tts_ready=True,
                ),
                _ryzen_9(voice_engines=("piper", "pocket-tts")),
            ],
        )
        dec_fb = plan.assignments["iris"]
        self.assertTrue(dec_fb.assigned)
        self.assertEqual(dec_fb.node_id, "ryzen-9")
        self.assertTrue(dec_fb.degraded)
        self.assertEqual(dec_fb.voice_engine, "pocket-tts")

    def test_empty_devices_duplicate_node_ids_and_malformed_awnode_status(self) -> None:
        aither = PersonaWorkload("aither", needs_gpu=True, min_vram_gb=8.0, voice_tier="clone")
        dec_empty = self.placer.assign(aither, [])
        self.assertFalse(dec_empty.assigned)
        self.assertIsNone(dec_empty.node_id)

        # Duplicate node_id entries: latest reading wins (e.g. second entry is gpu_asleep).
        dec_dup = self.placer.assign(
            aither,
            [_rtx_5090(gpu_asleep=False), _rtx_5090(gpu_asleep=True)],
        )
        self.assertFalse(dec_dup.assigned)
        self.assertEqual(dec_dup.rejected_nodes["rtx-5090"], "gpu-asleep")

        # Malformed awnode /status fields degrade safely without throwing.
        node = PersonaDevicePlacer.from_awnode_status(
            "weird-peer",
            "http://100.64.0.99:8090",
            {
                "status": "ok",
                "max_personas": "not-an-int",
                "active_personas": "oops",
                "latency_ms": "bad",
                "memory": {
                    "gpu": [
                        {"name": "NVIDIA GB10", "vram_total_mb": None, "utilization_pct": "[N/A]"}
                    ],
                    "system": None,
                    "unified": True,
                },
            },
        )
        self.assertEqual(node.node_id, "weird-peer")
        self.assertTrue(node.unified_memory)
        self.assertIsNone(node.gpu_utilization_pct)
        self.assertGreaterEqual(node.max_personas, 1)


class TestPersonaPlacementDaemonRoutes(unittest.TestCase):
    """HTTP TestClient tests for daemon.py /personas/* routes and awconnect scoping."""

    ROOT_TOKEN = "owner-root-token-persona-placement-test"
    PINNED_ORIGIN = "chrome-extension://hlmfknhcfhjjngckfpacgleffckpmphe"
    LOOP_HOST = {"host": "127.0.0.1:8362"}

    def setUp(self) -> None:
        try:
            from fastapi.testclient import TestClient  # noqa: F401
        except ImportError:
            self.skipTest("fastapi TestClient not installed")

        self._tmp = TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.homes_file = self.tmp_path / "persona-homes.json"
        self.reg_file = self.tmp_path / "harness_tokens.json"

        self._env_patch = patch.dict(
            os.environ,
            {
                ENV_HOMES_FILE: str(self.homes_file),
                "AITHER_DECISIONS_DIR": str(self.tmp_path / "decisions"),
                "AITHER_STEER_DIR": str(self.tmp_path / "steer"),
                "AITHER_HARNESS_TOKEN": self.ROOT_TOKEN,
            },
        )
        self._env_patch.start()
        os.environ.pop("AITHER_TRUSTED_EXTENSION_IDS", None)

        from fastapi.testclient import TestClient

        import adk.decisions.store as store_mod
        import adk.harnesses.daemon as daemon

        self._patches = [
            patch.object(daemon, "PRINCIPALS_PATH", self.reg_file),
        ]
        if hasattr(store_mod, "_STORE"):
            self._patches.append(patch.object(store_mod, "_STORE", None))
        # notify ships with awdk; a failed import here is a real break, not an option.
        import adk.decisions.notify as notify_mod

        self._patches.append(patch.object(notify_mod, "notify", lambda *a, **k: None))
        for p in self._patches:
            p.start()

        app = daemon.create_app(token=self.ROOT_TOKEN)
        self.client = TestClient(app)
        self.owner_headers = {"Authorization": f"Bearer {self.ROOT_TOKEN}"}

    def tearDown(self) -> None:
        for p in reversed(getattr(self, "_patches", [])):
            p.stop()
        if hasattr(self, "_env_patch"):
            self._env_patch.stop()
        if hasattr(self, "_tmp"):
            self._tmp.cleanup()

    def _pair_awconnect_token(self) -> str:
        started = self.client.post(
            "/pair/start",
            headers={"origin": self.PINNED_ORIGIN, **self.LOOP_HOST},
        )
        self.assertEqual(started.status_code, 200, started.text)
        data = started.json()
        approved = self.client.post(
            "/pair/approve",
            json={"code": data["code"]},
            headers=self.owner_headers,
        )
        self.assertEqual(approved.status_code, 200, approved.text)
        polled = self.client.post(
            "/pair/poll",
            json={"pair_id": data["pair_id"]},
            headers={"origin": self.PINNED_ORIGIN, **self.LOOP_HOST},
        )
        self.assertEqual(polled.status_code, 200, polled.text)
        return polled.json()["token"]

    def test_owner_assign_rebalance_and_homes_snapshot(self) -> None:
        devices = [_rtx_5090().to_dict(), _dgx_spark().to_dict(), _ryzen_9().to_dict()]

        # Owner assigns Aither -> RTX 5090
        r_assign = self.client.post(
            "/personas/assign",
            json={
                "persona": {
                    "persona_id": "aither",
                    "needs_gpu": True,
                    "min_vram_gb": 12.0,
                    "voice_tier": "clone",
                    "priority": 95,
                },
                "devices": devices,
            },
            headers=self.owner_headers,
        )
        self.assertEqual(r_assign.status_code, 200, r_assign.text)
        body = r_assign.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["decision"]["node_id"], "rtx-5090")

        # Owner rebalances with RTX 5090 entering gaming / gpu-sleep -> migrates to DGX Spark!
        sleeping_devices = [
            _rtx_5090(gpu_asleep=True, posture="gaming").to_dict(),
            _dgx_spark().to_dict(),
            _ryzen_9().to_dict(),
        ]
        r_reb = self.client.post(
            "/personas/rebalance",
            json={
                "personas": [
                    {
                        "persona_id": "aither",
                        "needs_gpu": True,
                        "min_vram_gb": 12.0,
                        "voice_tier": "clone",
                        "priority": 95,
                    },
                    {
                        "persona_id": "vera",
                        "needs_gpu": False,
                        "voice_tier": "fast-cpu",
                        "priority": 60,
                    },
                ],
                "devices": sleeping_devices,
            },
            headers=self.owner_headers,
        )
        self.assertEqual(r_reb.status_code, 200, r_reb.text)
        reb_data = r_reb.json()
        self.assertTrue(reb_data["ok"])
        self.assertEqual(reb_data["plan"]["assignments"]["aither"]["node_id"], "dgx-spark")
        self.assertEqual(reb_data["plan"]["assignments"]["vera"]["node_id"], "ryzen-9")
        self.assertTrue(
            any(
                m["persona_id"] == "aither" and m["reason"] == "source-gpu-sleep"
                for m in reb_data["plan"]["migrations"]
            )
        )

        # GET /personas/homes reflects the persisted rebalanced snapshot
        r_homes = self.client.get("/personas/homes", headers=self.owner_headers)
        self.assertEqual(r_homes.status_code, 200, r_homes.text)
        homes = r_homes.json()
        self.assertEqual(homes["summary"]["total_assigned"], 2)
        self.assertEqual(homes["assignments"]["aither"]["node_id"], "dgx-spark")
        self.assertEqual(homes["assignments"]["vera"]["node_id"], "ryzen-9")

        # Invalid payload returns 400 (not 500)
        r_bad = self.client.post(
            "/personas/assign",
            json={"persona": {"persona_id": "aither", "voice_tier": "invalid-tier"}, "devices": []},
            headers=self.owner_headers,
        )
        self.assertEqual(r_bad.status_code, 400)

    def test_awconnect_scoped_token_can_read_homes_but_refused_on_mutations(self) -> None:
        # Seed one assignment as owner first
        r_seed = self.client.post(
            "/personas/assign",
            json={
                "persona": {"persona_id": "lyra", "needs_gpu": True, "voice_tier": "neural"},
                "devices": [_dgx_spark().to_dict()],
            },
            headers=self.owner_headers,
        )
        self.assertEqual(r_seed.status_code, 200, r_seed.text)

        # Pair a real scoped awconnect token
        scoped_tok = self._pair_awconnect_token()
        scoped_headers = {"Authorization": f"Bearer {scoped_tok}"}

        # Scoped awconnect token CAN read GET /personas/homes
        r_get = self.client.get("/personas/homes", headers=scoped_headers)
        self.assertEqual(r_get.status_code, 200, r_get.text)
        self.assertEqual(r_get.json()["assignments"]["lyra"]["node_id"], "dgx-spark")

        # Scoped awconnect token is 403-refused on the mutating POSTs
        # /personas/assign and /personas/rebalance
        r_post_assign = self.client.post(
            "/personas/assign",
            json={
                "persona": {"persona_id": "aither", "needs_gpu": False, "voice_tier": "fast-cpu"},
                "devices": [_ryzen_9().to_dict()],
            },
            headers=scoped_headers,
        )
        self.assertEqual(r_post_assign.status_code, 403, r_post_assign.text)

        r_post_rebalance = self.client.post(
            "/personas/rebalance",
            json={"personas": [], "devices": []},
            headers=scoped_headers,
        )
        self.assertEqual(r_post_rebalance.status_code, 403, r_post_rebalance.text)

        # Unauthenticated requests are also rejected (401/403)
        r_unauth = self.client.get("/personas/homes")
        self.assertIn(r_unauth.status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()
