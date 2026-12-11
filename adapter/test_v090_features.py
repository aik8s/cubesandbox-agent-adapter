from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import yaml

from adapter.config import AdapterConfig, AuthContext
from adapter.core import AdapterError, CubeAdapter
from adapter.http_api import AdapterHttpServer, make_handler
from adapter.mcp_server import AdapterHttpClient, build_mcp_server
from adapter.test_support import FakeSandbox, FakeVolume, fake_template


class CubeSandboxV090FeaturesTest(unittest.TestCase):
    def setUp(self):
        FakeSandbox.reset()
        FakeVolume.created.clear()
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.profiles_path = self.root / "profiles.yaml"
        self.profiles_path.write_text(
            yaml.safe_dump(
                {
                    "profiles": {
                        "v090-governed": {
                            "template": "tpl-v090",
                            "checkpoints_enabled": True,
                            "allow_checkpoint_with_mounts": False,
                            "default_checkpoint_ttl_seconds": 3600,
                            "max_checkpoint_ttl_seconds": 7200,
                            "default_cpu_count": 2000,
                            "max_cpu_count": 8000,
                            "default_memory_mb": 1024,
                            "max_memory_mb": 4096,
                            "default_rootfs_size": "2Gi",
                            "max_rootfs_size": "8Gi",
                            "attachable_volumes": [
                                {
                                    "name": "datasets-ro",
                                    "volume_id": "vol-secret-ro-123",
                                    "mount_path": "/mnt/datasets",
                                    "read_only": True,
                                },
                                {
                                    "name": "scratch-rw",
                                    "volume_id": "vol-secret-rw-456",
                                    "mount_path": "/mnt/scratch",
                                    "read_only": False,
                                },
                            ],
                        },
                        "strict-no-overrides": {
                            "template": "tpl-v090",
                            "checkpoints_enabled": True,
                            "max_checkpoint_ttl_seconds": 600,
                        },
                    }
                }
            ),
            encoding="utf-8",
        )
        self.config = AdapterConfig(
            token="test-token-with-at-least-24-chars",
            session_hmac_key="test-session-hmac-key-with-32-characters",
            template="tpl-v090",
            profiles_file=str(self.profiles_path),
            audit_log=str(self.root / "audit.jsonl"),
        )
        self.adapter = CubeAdapter(
            self.config,
            sandbox_factory=FakeSandbox.create,
            sandbox_connector=FakeSandbox.connect,
            volume_factory=FakeVolume.create,
            volume_connector=lambda volume_id: FakeVolume(volume_id),
            volume_destroyer=lambda _volume_id: None,
            template_checker=fake_template,
            snapshot_deleter=lambda *_a, **_kw: True,
            start_gc=False,
        )
        self.auth = AuthContext(
            tenant_id="tenant-a",
            subject="user-a",
            roles=frozenset({"runtime"}),
        )

    def tearDown(self):
        self.adapter.close()
        self.temp.cleanup()

    def test_dynamic_resource_defaults_overrides_and_limits(self):
        # Defaults apply when caller omits overrides.
        lease_default = self.adapter.acquire(
            {"runtime": "mcp", "session_key": "s-default", "profile": "v090-governed"},
            self.auth,
        )
        sb0 = FakeSandbox.created[0]
        self.assertEqual(sb0.create_args["cpu_count"], 2000)
        self.assertEqual(sb0.create_args["memory_mb"], 1024)
        self.assertEqual(sb0.create_args["rootfs_size"], "2Gi")
        self.assertEqual(
            lease_default["resources"],
            {"cpu_count": 2000, "memory_mb": 1024, "rootfs_size": "2Gi"},
        )

        # Caller can scale up within profile bounds.
        lease_scaled = self.adapter.acquire(
            {
                "runtime": "mcp",
                "session_key": "s-scaled",
                "profile": "v090-governed",
                "cpu_count": 4000,
                "memory_mb": 2048,
                "rootfs_size": "4Gi",
            },
            self.auth,
        )
        sb1 = FakeSandbox.created[1]
        self.assertEqual(sb1.create_args["cpu_count"], 4000)
        self.assertEqual(sb1.create_args["memory_mb"], 2048)
        self.assertEqual(sb1.create_args["rootfs_size"], "4Gi")
        status = self.adapter.lease_status(lease_scaled["lease_ref"], {}, self.auth)
        self.assertEqual(status["resources"]["cpu_count"], 4000)
        self.assertEqual(status["runtime_spec"]["cpu_milli"], 4000)
        self.assertEqual(status["runtime_spec"]["memory_mb"], 2048)

        # Reusing active session with conflicting requested resources is rejected.
        with self.assertRaises(AdapterError) as conflict:
            self.adapter.acquire(
                {
                    "runtime": "mcp",
                    "session_key": "s-scaled",
                    "profile": "v090-governed",
                    "cpu_count": 8000,
                },
                self.auth,
            )
        self.assertEqual(conflict.exception.code, "session_resource_conflict")

        # Exceeding profile ceiling is denied.
        with self.assertRaises(AdapterError) as cpu_over:
            self.adapter.acquire(
                {
                    "runtime": "mcp",
                    "session_key": "s-over-cpu",
                    "profile": "v090-governed",
                    "cpu_count": 16000,
                },
                self.auth,
            )
        self.assertEqual(cpu_over.exception.code, "resource_limit_exceeded")

        with self.assertRaises(AdapterError) as rootfs_over:
            self.adapter.acquire(
                {
                    "runtime": "mcp",
                    "session_key": "s-over-disk",
                    "profile": "v090-governed",
                    "rootfs_size": "16Gi",
                },
                self.auth,
            )
        self.assertEqual(rootfs_over.exception.code, "resource_limit_exceeded")

        # Non-512Mi rootfs or non-whole-core CPU is rejected with 400.
        with self.assertRaises(AdapterError) as bad_cpu:
            self.adapter.acquire(
                {
                    "runtime": "mcp",
                    "session_key": "s-bad-cpu",
                    "profile": "v090-governed",
                    "cpu_count": 1500,
                },
                self.auth,
            )
        self.assertEqual(bad_cpu.exception.code, "invalid_cpu_count")

        with self.assertRaises(AdapterError) as bad_disk:
            self.adapter.acquire(
                {
                    "runtime": "mcp",
                    "session_key": "s-bad-disk",
                    "profile": "v090-governed",
                    "rootfs_size": "100Mi",
                },
                self.auth,
            )
        self.assertEqual(bad_disk.exception.code, "invalid_rootfs_size")

        # Profile without max_* ceilings denies overrides fail-closed.
        with self.assertRaises(AdapterError) as denied:
            self.adapter.acquire(
                {
                    "runtime": "mcp",
                    "session_key": "s-strict",
                    "profile": "strict-no-overrides",
                    "cpu_count": 2000,
                },
                self.auth,
            )
        self.assertEqual(denied.exception.code, "resource_override_denied")

    def test_checkpoint_ttl_and_fork_rootfs_guards(self):
        lease = self.adapter.acquire(
            {"runtime": "mcp", "session_key": "s-ckpt", "profile": "v090-governed"},
            self.auth,
        )
        # Default TTL applied when omitted.
        cp_default = self.adapter.checkpoint_create(lease["lease_ref"], {"name": "c1"}, self.auth)
        self.assertEqual(cp_default["ttl_seconds"], 3600)
        self.assertEqual(cp_default["expires_at"], "2026-12-12T00:00:00Z")
        self.assertEqual(FakeSandbox.created[0].last_snapshot_ttl, 3600)

        # Explicit TTL within max works; exceeding max is denied.
        cp_fs = self.adapter.checkpoint_create(
            lease["lease_ref"],
            {"name": "c2", "mode": "fs-only", "ttl_seconds": 1800},
            self.auth,
        )
        self.assertEqual(cp_fs["ttl_seconds"], 1800)
        self.assertEqual(FakeSandbox.created[0].last_snapshot_ttl, 1800)

        with self.assertRaises(AdapterError) as over_ttl:
            self.adapter.checkpoint_create(
                lease["lease_ref"], {"name": "c3", "ttl_seconds": 99999}, self.auth
            )
        self.assertEqual(over_ttl.exception.code, "checkpoint_ttl_exceeded")

        # Strict profile with only max_checkpoint_ttl_seconds enforces ceiling even if omitted.
        strict_lease = self.adapter.acquire(
            {"runtime": "mcp", "session_key": "s-strict-cp", "profile": "strict-no-overrides"},
            self.auth,
        )
        cp_strict = self.adapter.checkpoint_create(strict_lease["lease_ref"], {}, self.auth)
        self.assertEqual(cp_strict["ttl_seconds"], 600)

        # Fork from full checkpoint can expand rootfs within bounds.
        forked = self.adapter.checkpoint_fork(
            lease["lease_ref"],
            cp_default["checkpoint_ref"],
            {"branch": "b1", "rootfs_size": "4Gi", "cpu_count": 4000},
            self.auth,
        )
        self.assertEqual(forked["resources"]["rootfs_size"], "4Gi")
        self.assertEqual(FakeSandbox.created[-1].create_args["rootfs_size"], "4Gi")

        # Fork from fs-only checkpoint rejects rootfs_size expansion fail-closed.
        with self.assertRaises(AdapterError) as fs_resize:
            self.adapter.checkpoint_fork(
                lease["lease_ref"],
                cp_fs["checkpoint_ref"],
                {"branch": "b2", "rootfs_size": "4Gi"},
                self.auth,
            )
        self.assertEqual(fs_resize.exception.code, "checkpoint_rootfs_resize_unsupported")

    def test_governed_volume_hot_attach_and_redaction(self):
        # Discover exposes aliases and mount paths, NEVER raw volume_id.
        discovered = self.adapter.discover(self.auth)
        prof = next(p for p in discovered["profiles"] if p["name"] == "v090-governed")
        self.assertEqual(prof["capabilities"]["dynamic_resources"], "available")
        self.assertEqual(prof["capabilities"]["volume_hot_attach"], "available")
        self.assertNotIn("vol-secret-ro-123", json.dumps(discovered))
        self.assertEqual(
            prof["attachable_volumes"][0],
            {"name": "datasets-ro", "mount_path": "/mnt/datasets", "read_only": True},
        )

        lease = self.adapter.acquire(
            {"runtime": "mcp", "session_key": "s-vol", "profile": "v090-governed"},
            self.auth,
        )
        # Cannot downgrade profile read_only=True volume to writable.
        with self.assertRaises(AdapterError) as ro_err:
            self.adapter.volume_attach(
                lease["lease_ref"], {"volume": "datasets-ro", "read_only": False}, self.auth
            )
        self.assertEqual(ro_err.exception.code, "volume_read_only_required")

        # Unknown alias denied.
        with self.assertRaises(AdapterError) as denied_vol:
            self.adapter.volume_attach(lease["lease_ref"], {"volume": "unknown"}, self.auth)
        self.assertEqual(denied_vol.exception.code, "volume_denied")

        # Allowed read-only attach succeeds and hides raw volume_id.
        res = self.adapter.volume_attach(lease["lease_ref"], {"volume": "datasets-ro"}, self.auth)
        self.assertEqual(res["volume"], {"name": "datasets-ro", "mount_path": "/mnt/datasets", "read_only": True})
        self.assertNotIn("vol-secret-ro-123", json.dumps(res))
        self.assertEqual(
            FakeSandbox.created[0].attached_volumes,
            [("vol-secret-ro-123", "/mnt/datasets", True)],
        )

        # Duplicate attach rejected.
        with self.assertRaises(AdapterError) as dup:
            self.adapter.volume_attach(lease["lease_ref"], {"volume": "datasets-ro"}, self.auth)
        self.assertEqual(dup.exception.code, "volume_already_attached")

        # Writable volume can be narrowed to read_only=True by caller.
        res2 = self.adapter.volume_attach(
            lease["lease_ref"], {"volume": "scratch-rw", "read_only": True}, self.auth
        )
        self.assertTrue(res2["volume"]["read_only"])

        # Lease status reflects attached volumes and blocks checkpoints when allow_checkpoint_with_mounts=False.
        status = self.adapter.lease_status(lease["lease_ref"], {}, self.auth)
        self.assertTrue(status["volume_attached"])
        self.assertEqual(len(status["attached_volumes"]), 2)
        with self.assertRaises(AdapterError) as mount_cp:
            self.adapter.checkpoint_create(lease["lease_ref"], {"name": "blocked"}, self.auth)
        self.assertEqual(mount_cp.exception.code, "checkpoint_with_mount_denied")

    def test_http_and_mcp_routes_for_v090_features(self):
        import threading

        server = AdapterHttpServer(("127.0.0.1", 0), make_handler(self.adapter))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = AdapterHttpClient(
                f"http://127.0.0.1:{port}", "test-token-with-at-least-24-chars"
            )
            mcp = build_mcp_server(client, profile="v090-governed")
            tools = {t.name: t for t in mcp._tool_manager.list_tools()}
            self.assertIn("cube_volume_attach", tools)
            lease = client.post(
                "/v1/leases/acquire",
                {
                    "runtime": "mcp",
                    "session_key": "http-v090",
                    "profile": "v090-governed",
                    "cpu_count": 4000,
                    "memory_mb": 2048,
                    "rootfs_size": "4Gi",
                },
            )
            cp = client.post(
                f"/v1/leases/{lease['lease_ref']}/checkpoints",
                {"name": "ttl-snap", "ttl_seconds": 900},
            )
            self.assertEqual(cp["ttl_seconds"], 900)
            attached = client.post(
                f"/v1/leases/{lease['lease_ref']}/volumes/attach",
                {"volume": "datasets-ro"},
            )
            self.assertEqual(attached["volume"]["name"], "datasets-ro")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
