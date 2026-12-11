#!/usr/bin/env python3
"""Live end-to-end acceptance test of cubesandbox-agent-adapter against CubeSandbox v0.9.0.

Exercises governed dynamic CPU/memory/rootfs scale-up, v0.9 runtime_spec introspection,
checkpoint TTL (full and fs-only), fork with rootfs expansion, and live volume hot-attach
over both HTTP API and MCP stdio transport, then cleans up all created leases, snapshots,
and temporary volumes.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml
from cubesandbox import Config, Sandbox, Volume
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from adapter.config import AdapterConfig
from adapter.core import CubeAdapter
from adapter.http_api import AdapterHttpServer, make_handler


def _post(url: str, token: str, path: str, body: dict) -> tuple[int, dict]:
    resp = requests.post(
        f"{url}{path}",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json=body,
        timeout=120,
    )
    return resp.status_code, resp.json()


async def _run_mcp_checks(adapter_url: str, token: str, lease_ref: str) -> dict:
    env = {
        **os.environ,
        "CUBE_ADAPTER_URL": adapter_url,
        "CUBE_ADAPTER_TOKEN": token,
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "adapter.mcp_server", "--profile", "v090-live"],
        env=env,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            tool_names = {t.name for t in tools.tools}
            assert "cube_volume_attach" in tool_names

            # Hot-attach via MCP tool
            attach_res = await session.call_tool(
                "cube_volume_attach", {"lease_ref": lease_ref, "volume": "hot-dataset"}
            )
            attach_payload = json.loads(attach_res.content[0].text)

            # Verify mounted volume inside guest via MCP exec
            exec_res = await session.call_tool(
                "cube_exec",
                {
                    "lease_ref": lease_ref,
                    "cwd": "/tmp",
                    "command": "findmnt -n -o FSTYPE /mnt/hotdata && printf 'adapter-mcp-v090-ok' > /mnt/hotdata/proof.txt && sync && cat /mnt/hotdata/proof.txt",
                },
            )
            assert not getattr(exec_res, "isError", False), exec_res.content
            exec_payload = json.loads(exec_res.content[0].text)
            return {"attach": attach_payload, "exec": exec_payload}


def main() -> int:
    template = os.environ.get("CUBE_TEMPLATE_ID", "xfs-resize-template")
    cfg = Config(
        api_url=os.environ.get("CUBE_API_URL", "http://127.0.0.1:18870"),
        proxy_node_ip=os.environ.get("CUBE_PROXY_NODE_IP", "127.0.0.1"),
        proxy_port=int(os.environ.get("CUBE_PROXY_PORT_HTTP", "18869")),
        sandbox_domain=os.environ.get("CUBE_SANDBOX_DOMAIN", "cube.example.test"),
        request_timeout=45,
    )
    report: dict = {
        "suite": "adapter-v090-live",
        "backend": "v0.9.0",
        "sdk": "0.9.0",
        "template": template,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "checks": {},
        "result": "FAIL",
    }
    checks = report["checks"]

    vol = Volume.create(name=f"adapter-v090-hot-{int(time.time())}", driver="s3", config=cfg)
    leases: list[str] = []
    server: AdapterHttpServer | None = None
    adapter: CubeAdapter | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="cube-adapter-v090-") as tmp:
            root = Path(tmp)
            profiles_path = root / "profiles.yaml"
            profiles_path.write_text(
                yaml.safe_dump(
                    {
                        "profiles": {
                            "v090-live": {
                                "template": template,
                                "checkpoints_enabled": True,
                                "allow_checkpoint_with_mounts": True,
                                "default_checkpoint_ttl_seconds": 600,
                                "max_checkpoint_ttl_seconds": 1800,
                                "max_cpu_count": 4000,
                                "max_memory_mb": 2048,
                                "max_rootfs_size": "4Gi",
                                "max_active_leases_per_tenant": 4,
                                "sandbox_timeout_seconds": 300,
                                "attachable_volumes": [
                                    {
                                        "name": "hot-dataset",
                                        "volume_id": vol.volume_id,
                                        "mount_path": "/mnt/hotdata",
                                        "read_only": False,
                                    }
                                ],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            token = uuid.uuid4().hex + uuid.uuid4().hex
            config = AdapterConfig(
                token=token,
                session_hmac_key=uuid.uuid4().hex + uuid.uuid4().hex,
                template=template,
                profiles_file=str(profiles_path),
                audit_log=str(root / "audit.jsonl"),
            )
            adapter = CubeAdapter(config, start_gc=False)
            server = AdapterHttpServer(("127.0.0.1", 0), make_handler(adapter))
            port = server.server_address[1]
            url = f"http://127.0.0.1:{port}"
            threading.Thread(target=server.serve_forever, daemon=True).start()

            # 1. Discover & redaction check
            code, disc = _post(url, token, "/v1/profiles", {})
            assert code == 200, disc
            prof = disc["profiles"][0]
            assert prof["capabilities"]["dynamic_resources"] == "available"
            assert prof["capabilities"]["volume_hot_attach"] == "available"
            assert vol.volume_id not in json.dumps(disc)
            checks["discover_and_redaction"] = "PASS"

            # 2. Governed ceiling enforcement
            code, over = _post(
                url,
                token,
                "/v1/leases/acquire",
                {"runtime": "mcp", "session_key": "over-cpu", "profile": "v090-live", "cpu_count": 8000},
            )
            assert code == 403 and over["error"]["code"] == "resource_limit_exceeded", (code, over)
            checks["governed_ceiling_enforced"] = "PASS"

            # 3. Dynamic CPU / memory / rootfs scale-up acquire + guest verification
            code, lease = _post(
                url,
                token,
                "/v1/leases/acquire",
                {
                    "runtime": "mcp",
                    "session_key": "v090-scaled",
                    "profile": "v090-live",
                    "cpu_count": 4000,
                    "memory_mb": 2048,
                    "rootfs_size": "2Gi",
                },
            )
            assert code == 200, (code, lease)
            lease_ref = lease["lease_ref"]
            leases.append(lease_ref)

            code, st = _post(url, token, f"/v1/leases/{lease_ref}/status", {"refresh": True})
            assert code == 200, st
            assert st["runtime_spec"]["cpu_milli"] == 4000
            assert st["runtime_spec"]["memory_mb"] == 2048
            assert st["runtime_spec"]["disk_size_mb"] == 2048

            code, ex = _post(
                url,
                token,
                f"/v1/leases/{lease_ref}/exec",
                {
                    "command": "echo $(nproc) $(awk '/^MemTotal:/{print int($2/1024)}' /proc/meminfo) $(df -m / | awk 'NR==2{print $2}') && echo before-ckpt > /tmp/state.txt && sync"
                },
            )
            assert code == 200 and ex["exit_code"] == 0, ex
            g_cpu, g_mem, g_disk = map(int, ex["stdout"].strip().split())
            assert g_cpu == 4 and g_mem > 1700 and g_disk > 1700, (g_cpu, g_mem, g_disk)
            checks["dynamic_scale_up_and_runtime_spec"] = {
                "status": "PASS",
                "guest": {"cpus": g_cpu, "mem_mb": g_mem, "disk_mb": g_disk},
                "runtime_spec": st["runtime_spec"],
            }

            # 4. Checkpoint TTL (fs-only + full) + fork with rootfs_size expansion
            code, cp_fs = _post(
                url,
                token,
                f"/v1/leases/{lease_ref}/checkpoints",
                {"name": "v090-fs-ttl", "mode": "fs-only", "ttl_seconds": 900},
            )
            assert code == 201 and cp_fs["ttl_seconds"] == 900 and cp_fs.get("expires_at"), (code, cp_fs)

            # fs-only fork rejects rootfs_size expansion fail-closed
            code, bad_fork = _post(
                url,
                token,
                f"/v1/leases/{lease_ref}/checkpoints/{cp_fs['checkpoint_ref']}/fork",
                {"branch": "bad-fs-resize", "rootfs_size": "3Gi"},
            )
            assert code == 409 and bad_fork["error"]["code"] == "checkpoint_rootfs_resize_unsupported"

            # full checkpoint with default TTL (600) + rollback + fork with rootfs_size="3Gi"
            code, cp_full = _post(
                url,
                token,
                f"/v1/leases/{lease_ref}/checkpoints",
                {"name": "v090-full-ttl"},
            )
            assert code == 201 and cp_full["ttl_seconds"] == 600 and cp_full.get("expires_at"), (code, cp_full)

            code, fork_res = _post(
                url,
                token,
                f"/v1/leases/{lease_ref}/checkpoints/{cp_full['checkpoint_ref']}/fork",
                {"branch": "scaled-fork", "rootfs_size": "3Gi"},
            )
            assert code == 201, (code, fork_res)
            fork_ref = fork_res["lease_ref"]
            leases.append(fork_ref)
            code, fork_ex = _post(
                url,
                token,
                f"/v1/leases/{fork_ref}/exec",
                {"command": "echo $(df -m / | awk 'NR==2{print $2}') $(cat /tmp/state.txt)"},
            )
            assert code == 200 and fork_ex["exit_code"] == 0, fork_ex
            f_disk_str, f_marker = fork_ex["stdout"].strip().split()
            assert int(f_disk_str) > 2700 and f_marker == "before-ckpt", (f_disk_str, f_marker)
            checks["checkpoint_ttl_and_fork_rootfs_expand"] = {
                "status": "PASS",
                "fs_only_expires_at": cp_fs["expires_at"],
                "full_expires_at": cp_full["expires_at"],
                "forked_disk_mb": int(f_disk_str),
            }

            # 5. Live Volume Hot-Attach via MCP stdio (`cube_volume_attach`)
            mcp_res = asyncio.run(_run_mcp_checks(url, token, lease_ref))
            assert mcp_res["attach"]["volume"]["name"] == "hot-dataset"
            assert vol.volume_id not in json.dumps(mcp_res)
            out_lines = [line.strip() for line in mcp_res["exec"]["stdout"].strip().splitlines()]
            assert out_lines[0] == "virtiofs" and out_lines[-1] == "adapter-mcp-v090-ok", out_lines
            checks["mcp_live_volume_hot_attach"] = {
                "status": "PASS",
                "fstype": out_lines[0],
                "guest_rw": out_lines[-1],
            }

            # 6. Release all leases cleanly (including checkpoints)
            for ref in reversed(leases):
                code, rel = _post(url, token, f"/v1/leases/{ref}/release", {"action": "kill"})
                assert code == 200, (ref, code, rel)
            leases.clear()

            report["result"] = "PASS"
            report["leftover_sandboxes"] = len(Sandbox.list(config=cfg))
    finally:
        if server is not None and adapter is not None:
            for ref in reversed(leases):
                try:
                    adapter.release(ref, {"action": "kill"})
                except Exception:
                    pass
        if server is not None:
            server.shutdown()
            server.server_close()
        if adapter is not None:
            adapter.close()
        for _ in range(10):
            try:
                Volume.destroy(vol.volume_id, config=cfg)
                break
            except Exception:
                time.sleep(1)

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
