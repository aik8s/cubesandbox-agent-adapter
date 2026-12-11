"""Policy-controlled CubeSandbox execution broker."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re
import shlex
import socket
import threading
import time
import uuid
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from pathlib import PurePosixPath
from typing import Any, Callable, Dict, Iterator, Optional, Tuple

from cubesandbox import (
    PtySize,
    Sandbox,
    SandboxNotFoundError,
    Template,
    Volume,
    VolumeMount,
    VolumeNotFoundError,
)

from .audit import AuditManager
from .audit_journal import AuditUnavailable
from .audited import LEASE_RECOVERY_ACTIONS, _action, _exec_lock, audited_adapter
from .auth import Authenticator, AuthFailure
from .backend_config import BackendConfig, BackendRegistry
from .config import AdapterConfig, AuthContext, ProfileConfig, parse_rootfs_size_mib
from .mcp_policy import GatewayClient, load_mcp_policies
from .metrics import AdapterMetrics
from .state import (
    CheckpointRecord,
    JobRecord,
    LeaseRecord,
    StateStore,
    TaskPlanRecord,
    TaskRecord,
    build_state_store,
)
from .task_config import TaskOutputConfig, TaskTemplateConfig
from .template_config import load_template_presets

VERSION = "0.8.0"
MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_COMMAND_BYTES = 16 * 1024
MAX_FILE_BYTES = 256 * 1024
MAX_ARTIFACT_BYTES = 8 * 1024 * 1024
MAX_OUTPUT_BYTES = 64 * 1024
MAX_JOB_OUTPUT_BYTES = 1024 * 1024
ALLOWED_FILE_ROOTS = ("/tmp", "/workspace")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
LEASE_REF_RE = re.compile(r"^lease_[a-f0-9]{20}$")
JOB_REF_RE = re.compile(r"^job_[a-f0-9]{20}$")
PTY_REF_RE = re.compile(r"^pty_[a-f0-9]{20}$")
CHECKPOINT_REF_RE = re.compile(r"^checkpoint_[a-f0-9]{20}$")
TASK_PLAN_REF_RE = re.compile(r"^plan_[a-f0-9]{20}$")
TASK_REF_RE = re.compile(r"^task_[a-f0-9]{20}$")


class AdapterError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class ExecutionUncertain(AdapterError):
    """An execution result was durably recorded as unknown, not successful."""

    def __init__(self, lease_ref: str, *, timed_out: bool = False) -> None:
        self.lease_ref = lease_ref
        super().__init__(
            504 if timed_out else 502,
            "execution_timeout" if timed_out else "execution_outcome_unknown",
            "execution outcome is unknown; lease quarantined; do not retry; inspect status or release with action=kill; use asynchronous jobs for long commands",
        )


@dataclass
class ReadinessCache:
    checked_at: float = 0.0
    result: Optional[Dict[str, Any]] = None


def _digest(value: str, length: int = 12) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def _request_id(value: Any) -> str:
    if isinstance(value, str) and REQUEST_ID_RE.fullmatch(value):
        return value
    return uuid.uuid4().hex[:16]


def _required_string(body: Dict[str, Any], key: str, maximum: int) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise AdapterError(400, "invalid_request", f"{key} must be a non-empty string")
    if len(value.encode("utf-8")) > maximum:
        raise AdapterError(413, "value_too_large", f"{key} exceeds the size limit")
    return value


def _bounded_string(body: Dict[str, Any], key: str, maximum: int) -> str:
    value = body.get(key)
    if not isinstance(value, str):
        raise AdapterError(400, "invalid_request", f"{key} must be a string")
    if len(value.encode("utf-8")) > maximum:
        raise AdapterError(413, "value_too_large", f"{key} exceeds the size limit")
    return value


def _safe_path(value: Any) -> str:
    if not isinstance(value, str) or not value.startswith("/"):
        raise AdapterError(400, "invalid_path", "path must be absolute")
    candidate = PurePosixPath(value)
    if ".." in candidate.parts:
        raise AdapterError(403, "path_denied", "path traversal is not allowed")
    normalized = str(candidate)
    if not any(
        normalized == root or normalized.startswith(root + "/") for root in ALLOWED_FILE_ROOTS
    ):
        raise AdapterError(403, "path_denied", "path must remain under /workspace or /tmp")
    return normalized


def _truncate(value: str, maximum: int = MAX_OUTPUT_BYTES) -> Tuple[str, bool]:
    raw = value.encode("utf-8")
    if len(raw) <= maximum:
        return value, False
    return raw[:maximum].decode("utf-8", errors="replace"), True


def _default_auth() -> AuthContext:
    return AuthContext(
        tenant_id="default",
        subject="direct-call",
        roles=frozenset({"runtime", "admin"}),
    )


@audited_adapter
class CubeAdapter:
    def __init__(
        self,
        config: AdapterConfig,
        sandbox_factory: Callable[..., Any] = Sandbox.create,
        *,
        sandbox_connector: Callable[..., Any] = Sandbox.connect,
        volume_factory: Callable[..., Any] = Volume.create,
        volume_connector: Callable[..., Any] = Volume.connect,
        volume_destroyer: Callable[..., Any] = Volume.destroy,
        template_checker: Callable[..., Any] = Template.get,
        snapshot_deleter: Callable[..., Any] = Sandbox.delete_snapshot,
        state_store: Optional[StateStore] = None,
        metrics: Optional[AdapterMetrics] = None,
        audit: Optional[AuditManager] = None,
        mcp_client_factory: Callable[..., Any] = GatewayClient,
        start_gc: bool = True,
    ) -> None:
        self.config = config
        self.profiles = config.profiles()
        if any(
            profile.keepalive_enabled
            and config.keepalive_interval_seconds * 2 >= profile.sandbox_timeout_seconds
            for profile in self.profiles.values()
        ):
            raise RuntimeError("keepalive interval must be less than half the sandbox timeout")
        self.backends = BackendRegistry(config.backends_file)
        self.template_presets = load_template_presets(config.template_presets_file)
        self.mcp_policies = load_mcp_policies(config.mcp_policies_file)
        for name, profile in list(self.profiles.items()):
            self.backends.get(profile.backend_id)
            if profile.mcp_policy:
                if profile.mcp_policy not in self.mcp_policies:
                    raise RuntimeError("profile MCP policy is not registered")
                if profile.network.get("allow_public_traffic") is not False:
                    raise RuntimeError("governed MCP requires private sandbox traffic")
                if profile.checkpoints_enabled:
                    raise RuntimeError(
                        "MCP checkpoints require token-rotation-safe capture; disable checkpoints on MCP profiles"
                    )
            if profile.template_preset:
                preset = self.template_presets.get(profile.template_preset)
                if preset is None or preset.backend_id != profile.backend_id:
                    raise RuntimeError(
                        "profile template preset is missing or belongs to another backend"
                    )
                self.profiles[name] = replace(profile, template=preset.template)
        self.task_templates: Dict[str, TaskTemplateConfig] = config.task_templates(self.profiles)
        self.authenticator = Authenticator(config)
        self.metrics = metrics or AdapterMetrics()
        self.state = state_store or build_state_store(
            config.state_backend_url,
            prefix=config.state_prefix,
            encryption_key=config.state_encryption_key,
        )
        if config.replicas > 1 and (
            not self.state.durable
            or (config.audit_mode == "required" and not config.audit_database_url)
        ):
            self.state.close()
            raise RuntimeError(
                "multiple replicas require durable state and a PostgreSQL required-audit authority"
            )
        self.audit = audit or AuditManager.from_config(config, self.metrics)
        self._sandbox_factory = sandbox_factory
        self._sandbox_connector = sandbox_connector
        self._volume_factory = volume_factory
        self._volume_connector = volume_connector
        self._volume_destroyer = volume_destroyer
        self._template_checker = template_checker
        self._snapshot_deleter = snapshot_deleter
        self._mcp_client_factory = mcp_client_factory
        self._handles: Dict[str, Any] = {}
        self._handles_lock = threading.RLock()
        self._readiness = ReadinessCache()
        self._readiness_lock = threading.Lock()
        self._stop = threading.Event()
        self._gc_thread: Optional[threading.Thread] = None
        if start_gc:
            self._gc_thread = threading.Thread(target=self._gc_loop, daemon=True)
            self._gc_thread.start()

    # Authentication -------------------------------------------------

    def authenticate(
        self, authorization: Optional[str], *, peer_subject: Optional[str] = None
    ) -> AuthContext:
        try:
            return self.authenticator.authenticate(authorization, peer_subject=peer_subject)
        except AuthFailure as error:
            raise AdapterError(error.status, error.code, error.message) from error

    @staticmethod
    def authorize(auth: AuthContext, action: str) -> None:
        if not auth.permits_action(action):
            raise AdapterError(403, "action_denied", f"action {action!r} is not allowed")

    # Lease lifecycle ------------------------------------------------

    def acquire(self, body: Dict[str, Any], auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        started = time.perf_counter()
        runtime = _required_string(body, "runtime", 32).lower()
        if runtime not in {"openclaw", "dsh", "hermes", "mcp"}:
            raise AdapterError(400, "invalid_runtime", "unsupported runtime")
        if not auth.permits_runtime(runtime):
            raise AdapterError(403, "runtime_denied", "runtime is not allowed")
        session_key = _required_string(body, "session_key", 512)
        profile_name = body.get("profile", "offline-code")
        if not isinstance(profile_name, str) or profile_name not in self.profiles:
            raise AdapterError(403, "profile_denied", "profile is not available")
        if not auth.permits_profile(profile_name):
            raise AdapterError(403, "profile_denied", "profile is not allowed")
        profile = self.profiles[profile_name]
        if runtime not in profile.allowed_runtimes:
            raise AdapterError(403, "profile_denied", "runtime is not allowed by profile")

        session_hash = hmac.new(
            self.config.session_hmac_key.encode("utf-8"),
            (
                f"{auth.tenant_id}\0{session_key}"
                if profile.backend_id == "default" and profile.name == "offline-code"
                else f"{auth.tenant_id}\0{profile.backend_id}\0{profile.name}\0{session_key}"
            ).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:24]
        request_id = _request_id(body.get("request_id"))
        session_lock = f"session:{auth.tenant_id}:{runtime}:{session_hash}"

        with self.state.lock(session_lock, self.config.lock_ttl_seconds):
            existing_ref = self.state.get_session(auth.tenant_id, runtime, session_hash)
            existing = self.state.get_lease(existing_ref) if existing_ref else None
            if (
                existing is None
                and profile.backend_id == "default"
                and profile.name != "offline-code"
            ):
                legacy_hash = hmac.new(
                    self.config.session_hmac_key.encode(),
                    f"{auth.tenant_id}\0{session_key}".encode(),
                    hashlib.sha256,
                ).hexdigest()[:24]
                legacy_ref = self.state.get_session(auth.tenant_id, runtime, legacy_hash)
                candidate = self.state.get_lease(legacy_ref) if legacy_ref else None
                if (
                    candidate
                    and candidate.profile == profile.name
                    and candidate.backend_id == "default"
                ):
                    existing = candidate
            if existing and existing.state != "released":
                if existing.profile != profile.name or existing.backend_id != profile.backend_id:
                    raise AdapterError(
                        409, "session_policy_conflict", "session is bound to a different policy"
                    )
                req_cpu, req_mem, req_rootfs = self._resolve_resource_request(
                    profile, body, apply_defaults=False
                )
                if (
                    (req_cpu is not None and req_cpu != existing.cpu_count)
                    or (req_mem is not None and req_mem != existing.memory_mb)
                    or (req_rootfs is not None and req_rootfs != existing.rootfs_size)
                ):
                    raise AdapterError(
                        409,
                        "session_resource_conflict",
                        "active session is already bound to different resource limits",
                    )
                self._backend(existing)
                reused = self._reuse_or_expire_lease(existing, request_id, started)
                if reused is not None:
                    return reused

            active = [
                record
                for record in self.state.list_leases(auth.tenant_id)
                if record.state != "released"
            ]
            if len(active) >= profile.max_active_leases_per_tenant:
                raise AdapterError(
                    429,
                    "lease_quota_exceeded",
                    "tenant active lease quota has been reached",
                )

            cpu_count, memory_mb, rootfs_size = self._resolve_resource_request(
                profile, body, apply_defaults=True
            )
            volume, volume_id, volume_owned, volume_mounts = self._workspace(
                profile, auth, session_hash
            )
            del volume
            create_args: Dict[str, Any] = {
                "template": profile.template,
                "timeout": profile.sandbox_timeout_seconds,
                "lifecycle": profile.lifecycle,
                "allow_internet_access": profile.allow_internet_access,
                "network": profile.network,
                "metadata": {
                    "runtime": runtime,
                    "purpose": "agent-adapter",
                    "tenant": _digest(auth.tenant_id, 16),
                    "session": session_hash,
                    "policy": profile.name,
                },
            }
            if cpu_count is not None:
                create_args["cpu_count"] = cpu_count
            if memory_mb is not None:
                create_args["memory_mb"] = memory_mb
            if rootfs_size is not None:
                create_args["rootfs_size"] = rootfs_size
            if profile.distribution_scope:
                create_args["distribution_scope"] = list(profile.distribution_scope)
            if volume_mounts:
                create_args["volume_mounts"] = volume_mounts
            backend = self.backends.get(profile.backend_id)
            create_args.update(backend.kwargs())
            if profile.mcp_policy:
                create_args["mcp"] = self.mcp_policies[profile.mcp_policy].launch_config()
            preset = self.template_presets.get(profile.template_preset or "")
            preset_files: dict[str, str] = {}
            if preset is not None:
                env, preset_files = preset.materialize()
                if env:
                    create_args["env_vars"] = env

            try:
                sandbox = self._sandbox_factory(**create_args)
                gateway_token = None
                if profile.mcp_policy:
                    try:
                        gateway_token = sandbox.get_mcp_token()
                        if not isinstance(gateway_token, str) or not gateway_token:
                            raise RuntimeError("gateway token is unavailable")
                    except Exception as error:
                        sandbox.kill()
                        raise AdapterError(
                            409, "mcp_setup_failed", "MCP setup failed; sandbox removed"
                        ) from error
                if preset is not None:
                    try:
                        for path, content in preset_files.items():
                            sandbox.files.make_dir(str(PurePosixPath(path).parent), user="root")
                            sandbox.files.write(path, content, user="root")
                            result = sandbox.commands.run(
                                "chmod 600 -- " + shlex.quote(path), user="root", timeout=30
                            )
                            if result.exit_code != 0:
                                raise RuntimeError(
                                    "template file permissions could not be restricted"
                                )
                        for argv in (preset.bootstrap_argv, preset.preflight_argv):
                            if (
                                argv
                                and sandbox.commands.run(
                                    shlex.join(argv), user="root", timeout=30
                                ).exit_code
                            ):
                                raise RuntimeError("internal template preflight failed")
                    except Exception as error:
                        sandbox.kill()
                        raise AdapterError(
                            409,
                            "template_setup_failed",
                            "internal template setup failed; sandbox removed",
                        ) from error
            except Exception:
                if volume_owned and volume_id and not profile.workspace.retain_on_kill:
                    try:
                        self._volume_destroyer(volume_id, **backend.kwargs())
                    except Exception:
                        pass
                raise
            lease = LeaseRecord(
                lease_ref=f"lease_{uuid.uuid4().hex[:20]}",
                tenant_id=auth.tenant_id,
                runtime=runtime,
                session_hash=session_hash,
                profile=profile.name,
                sandbox_id=str(sandbox.sandbox_id),
                sandbox_ref=str(sandbox.sandbox_id)[:8],
                traffic_access_token=getattr(sandbox, "traffic_access_token", None),
                volume_id=volume_id,
                volume_owned=volume_owned,
                volume_retain_on_kill=profile.workspace.retain_on_kill,
                backend_id=profile.backend_id,
                backend_fingerprint=backend.fingerprint,
                template_version=preset.version if preset is not None else None,
                mcp_gateway_token=gateway_token,
                cpu_count=cpu_count,
                memory_mb=memory_mb,
                rootfs_size=rootfs_size,
            )
            self.state.put_lease(lease)
            with self._handles_lock:
                self._handles[lease.lease_ref] = sandbox
            result = self._lease_result(lease, reused=False)
            audit_extra: Dict[str, Any] = {"reused": False}
            if cpu_count is not None:
                audit_extra["cpu_count"] = cpu_count
            if memory_mb is not None:
                audit_extra["memory_mb"] = memory_mb
            if rootfs_size is not None:
                audit_extra["rootfs_size"] = rootfs_size
            self._audit(lease, "acquire", request_id, "ok", started, **audit_extra)
            self._refresh_gauges()
            return result

    def lease_status(
        self,
        lease_ref: str,
        body: Optional[Dict[str, Any]] = None,
        auth: Optional[AuthContext] = None,
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        body = body or {}
        record = self._lease(lease_ref, auth)
        live_state = record.state
        if bool(body.get("refresh", True)) and record.state != "released":
            try:
                sandbox = self._sandbox(record)
                info = sandbox.get_info()
                raw_state = getattr(info, "state", None)
                if raw_state is None and isinstance(info, dict):
                    raw_state = info.get("state")
                live_state = (
                    str(getattr(raw_state, "value", raw_state)) if raw_state else record.state
                )
                record.state = live_state
                runtime_spec = self._extract_runtime_spec(info)
                if runtime_spec:
                    record.runtime_spec = runtime_spec
                record.last_used_at = time.time()
                self.state.put_lease(record)
            except SandboxNotFoundError:
                live_state = "expired"
                record.state = live_state
                record.last_error = "SandboxNotFoundError"
                self.state.put_lease(record)
            except Exception as error:
                record.last_error = type(error).__name__
                self.state.put_lease(record)
        profile = self.profiles[record.profile]
        status_payload: Dict[str, Any] = {
            "executor": "cubesandbox-microvm",
            "lease_ref": record.lease_ref,
            "sandbox_ref": record.sandbox_ref,
            "runtime": record.runtime,
            "profile": record.profile,
            "state": live_state,
            "created_at": _timestamp(record.created_at),
            "last_used_at": _timestamp(record.last_used_at),
            "expires_in_seconds": max(
                0, int(profile.lease_idle_ttl_seconds - (time.time() - record.last_used_at))
            ),
            "volume_attached": bool(record.volume_id or record.attached_volumes),
            "attached_volumes": list(record.attached_volumes),
            "jobs": len(self.state.list_jobs(lease_ref=record.lease_ref)),
            "checkpoints": len(self.state.list_checkpoints(record.lease_ref)),
            "recoverable": self.state.durable,
            "backend_id": record.backend_id,
            "template_version": record.template_version,
            "quarantined": bool(
                self.audit.journal and self.audit.journal.lease_quarantined(lease_ref)
            ),
        }
        resources = self._lease_resources(record)
        if resources:
            status_payload["resources"] = resources
        if record.runtime_spec:
            status_payload["runtime_spec"] = dict(record.runtime_spec)
        return status_payload

    def list_leases(self, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        tenant = None if auth.is_admin else auth.tenant_id
        records = sorted(
            self.state.list_leases(tenant), key=lambda item: item.created_at, reverse=True
        )
        return {
            "leases": [
                {
                    "lease_ref": item.lease_ref,
                    "sandbox_ref": item.sandbox_ref,
                    "tenant": item.tenant_id if auth.is_admin else None,
                    "runtime": item.runtime,
                    "profile": item.profile,
                    "state": item.state,
                    "created_at": _timestamp(item.created_at),
                    "last_used_at": _timestamp(item.last_used_at),
                }
                for item in records
            ]
        }

    def release(
        self,
        lease_ref: str,
        body: Dict[str, Any],
        auth: Optional[AuthContext] = None,
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        record = self._lease(lease_ref, auth, allow_released=True)
        action = body.get("action", "pause")
        if action not in {"pause", "kill"}:
            raise AdapterError(400, "invalid_action", "action must be pause or kill")
        if (
            action != "kill"
            and self.audit.journal
            and self.audit.journal.lease_quarantined(lease_ref)
        ):
            raise AdapterError(
                409,
                "lease_quarantined",
                "uncertain execution requires inspection or kill, not pause",
            )
        request_id = _request_id(body.get("request_id"))
        started = time.perf_counter()
        with self._lease_lock(record):
            if action == "pause":
                sandbox = self._sandbox(record)
                sandbox.pause(wait=True)
                record.state = "paused"
                record.last_used_at = time.time()
                record.version += 1
                self.state.put_lease(record)
            else:
                if record.state != "released":
                    try:
                        self._sandbox(record).kill()
                    except SandboxNotFoundError:
                        pass
                    record.state = "released"
                    record.last_used_at = time.time()
                    record.version += 1
                    self.state.put_lease(record)
                    with self._handles_lock:
                        self._handles.pop(record.lease_ref, None)
                try:
                    for checkpoint in self.state.list_checkpoints(record.lease_ref):
                        self._snapshot_deleter(
                            checkpoint.snapshot_id, **self._backend(record).kwargs()
                        )
                        self.state.delete_checkpoint(checkpoint)
                except Exception as error:
                    self._audit(
                        record,
                        "release",
                        request_id,
                        "error",
                        started,
                        release_action=action,
                        cleanup_pending=True,
                    )
                    self._refresh_gauges()
                    raise AdapterError(
                        502,
                        "checkpoint_cleanup_failed",
                        "sandbox stopped but checkpoint cleanup must be retried",
                    ) from error
                self._destroy_owned_volume(record)
                self.state.delete_lease(record)
        self._audit(record, "release", request_id, "ok", started, release_action=action)
        self._refresh_gauges()
        return {
            "executor": "cubesandbox-microvm",
            "sandbox_ref": record.sandbox_ref,
            "request_id": request_id,
            "action": action,
        }

    # Synchronous execution -----------------------------------------

    def exec(
        self,
        lease_ref: str,
        body: Dict[str, Any],
        auth: Optional[AuthContext] = None,
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        record = self._lease(lease_ref, auth)
        command = _required_string(body, "command", MAX_COMMAND_BYTES)
        cwd = body.get("cwd")
        if cwd is not None:
            cwd = _safe_path(cwd)
        profile = self.profiles[record.profile]
        timeout_ms = body.get("timeout_ms", 60_000)
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms < 1:
            raise AdapterError(400, "invalid_timeout", "timeout_ms must be a positive integer")
        timeout_ms = min(timeout_ms, profile.max_command_seconds * 1000)
        request_id = _request_id(body.get("request_id"))
        started = time.perf_counter()
        try:
            with (
                nullcontext()
                if _exec_lock.get() == (id(self), record.lease_ref)
                else self._lease_lock(record, profile.max_command_seconds + 60)
            ):
                try:
                    sandbox = self._sandbox(record)
                    sandbox.get_info()
                    result = sandbox.commands.run(command, cwd=cwd, timeout=timeout_ms / 1000)
                except SandboxNotFoundError as error:
                    raise AdapterError(
                        410, "sandbox_expired", "sandbox no longer exists; acquire a new lease"
                    ) from error
                self._touch(record, "running")
            stdout, stdout_truncated = _truncate(result.stdout or "")
            stderr, stderr_truncated = _truncate(result.stderr or "")
            response = {
                "executor": "cubesandbox-microvm",
                "sandbox_ref": record.sandbox_ref,
                "request_id": request_id,
                "exit_code": result.exit_code,
                "stdout": stdout,
                "stderr": stderr,
                "stdout_truncated": stdout_truncated,
                "stderr_truncated": stderr_truncated,
                "duration_ms": round((time.perf_counter() - started) * 1000),
            }
            self._audit(
                record,
                "exec",
                request_id,
                "ok",
                started,
                command_sha256=_digest(command, 16),
                exit_code=result.exit_code,
            )
            return response
        except Exception as error:
            self._audit(
                record,
                "exec",
                request_id,
                "error",
                started,
                command_sha256=_digest(command, 16),
                error_type=type(error).__name__,
            )
            if isinstance(error, (AdapterError, AuditUnavailable)):
                raise
            timed_out = isinstance(error, TimeoutError) or (
                "timed out" in str(error).lower()
                or "timeout" in type(error).__name__.lower()
                or "deadline_exceeded" in str(error).lower()
                or "deadline exceeded" in str(error).lower()
            )
            raise ExecutionUncertain(record.lease_ref, timed_out=timed_out) from error

    # Safe filesystem and artifacts ---------------------------------

    def read(
        self, lease_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        return self._file_operation("read", lease_ref, body, auth)

    def write(
        self, lease_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        return self._file_operation("write", lease_ref, body, auth)

    def list_files(
        self, lease_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        return self._file_operation("list", lease_ref, body, auth)

    def stat_file(
        self, lease_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        return self._file_operation("stat", lease_ref, body, auth)

    def make_dir(
        self, lease_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        return self._file_operation("mkdir", lease_ref, body, auth)

    def remove_file(
        self, lease_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        return self._file_operation("remove", lease_ref, body, auth)

    def move_file(
        self, lease_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        return self._file_operation("move", lease_ref, body, auth)

    def _file_operation(
        self,
        action: str,
        lease_ref: str,
        body: Dict[str, Any],
        auth: Optional[AuthContext],
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        record = self._lease(lease_ref, auth)
        path = _safe_path(body.get("path"))
        destination = _safe_path(body.get("destination")) if action == "move" else None
        request_id = _request_id(body.get("request_id"))
        started = time.perf_counter()
        with self._lease_lock(record):
            files = self._sandbox(record).files
            if action == "read":
                content = files.read(path)
                content, truncated = _truncate(content)
                result: Dict[str, Any] = {"path": path, "content": content, "truncated": truncated}
            elif action == "write":
                content = _bounded_string(body, "content", MAX_FILE_BYTES)
                files.write(path, content)
                result = {"path": path, "bytes": len(content.encode("utf-8"))}
            elif action == "list":
                entries = files.list(path)
                result = {"path": path, "entries": _redact_entries(entries)}
            elif action == "stat":
                result = {"path": path, "entry": _redact_entry(files.stat(path))}
            elif action == "mkdir":
                result = {"path": path, "entry": _redact_entry(files.make_dir(path))}
            elif action == "remove":
                files.remove(path)
                result = {"path": path, "removed": True}
            elif action == "move":
                assert destination is not None
                result = {
                    "path": path,
                    "destination": destination,
                    "entry": _redact_entry(files.rename(path, destination)),
                }
            else:  # pragma: no cover - internal invariant
                raise AssertionError(action)
            self._touch(record, "running")
        self._audit(
            record,
            action,
            request_id,
            "ok",
            started,
            path_sha256=_digest(path, 16),
            **({"destination_sha256": _digest(destination, 16)} if destination is not None else {}),
        )
        return {
            "executor": "cubesandbox-microvm",
            "sandbox_ref": record.sandbox_ref,
            "request_id": request_id,
            **result,
        }

    def artifact_upload(
        self, lease_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        record = self._lease(lease_ref, auth)
        path = _safe_path(body.get("path"))
        encoded = _required_string(body, "content_base64", (MAX_ARTIFACT_BYTES * 4 // 3) + 16)
        try:
            content = base64.b64decode(encoded, validate=True)
        except ValueError as error:
            raise AdapterError(400, "invalid_base64", "content_base64 is invalid") from error
        if len(content) > MAX_ARTIFACT_BYTES:
            raise AdapterError(413, "artifact_too_large", "artifact exceeds the size limit")
        request_id = _request_id(body.get("request_id"))
        started = time.perf_counter()
        with self._lease_lock(record):
            self._sandbox(record).files.write(path, content)
            self._touch(record, "running")
        digest = hashlib.sha256(content).hexdigest()
        self._audit(
            record,
            "artifact_upload",
            request_id,
            "ok",
            started,
            path_sha256=_digest(path, 16),
            content_sha256=digest,
            bytes=len(content),
        )
        return {
            "executor": "cubesandbox-microvm",
            "sandbox_ref": record.sandbox_ref,
            "request_id": request_id,
            "path": path,
            "bytes": len(content),
            "sha256": digest,
        }

    def artifact_download(
        self, lease_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        record = self._lease(lease_ref, auth)
        path = _safe_path(body.get("path"))
        request_id = _request_id(body.get("request_id"))
        started = time.perf_counter()
        with self._lease_lock(record):
            sandbox = self._sandbox(record)
            entry = sandbox.files.stat(path)
            size = _entry_size(entry)
            if size is not None and size > MAX_ARTIFACT_BYTES:
                raise AdapterError(413, "artifact_too_large", "artifact exceeds the size limit")
            command = f"base64 -w0 -- {shlex.quote(path)}"
            result = sandbox.commands.run(command, timeout=60)
            if result.exit_code != 0:
                raise AdapterError(404, "artifact_not_found", "artifact could not be read")
            try:
                content = base64.b64decode(result.stdout, validate=True)
            except ValueError as error:
                raise AdapterError(
                    502, "invalid_artifact", "sandbox returned invalid data"
                ) from error
            if len(content) > MAX_ARTIFACT_BYTES:
                raise AdapterError(413, "artifact_too_large", "artifact exceeds the size limit")
            self._touch(record, "running")
        digest = hashlib.sha256(content).hexdigest()
        self._audit(
            record,
            "artifact_download",
            request_id,
            "ok",
            started,
            path_sha256=_digest(path, 16),
            content_sha256=digest,
            bytes=len(content),
        )
        return {
            "executor": "cubesandbox-microvm",
            "sandbox_ref": record.sandbox_ref,
            "request_id": request_id,
            "path": path,
            "bytes": len(content),
            "sha256": digest,
            "content_base64": base64.b64encode(content).decode("ascii"),
        }

    # Durable asynchronous jobs -------------------------------------

    def job_start(
        self, lease_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        record = self._lease(lease_ref, auth)
        command = _required_string(body, "command", MAX_COMMAND_BYTES)
        cwd = _safe_path(body.get("cwd", "/workspace"))
        profile = self.profiles[record.profile]
        job_ref = f"job_{uuid.uuid4().hex[:20]}"
        root = f"/tmp/cube-adapter-jobs/{job_ref}"
        script_path = f"{root}/command.sh"
        stdout_path = f"{root}/stdout"
        stderr_path = f"{root}/stderr"
        exit_path = f"{root}/exit-code"
        request_id = _request_id(body.get("request_id"))
        started = time.perf_counter()
        with self._lease_lock(record):
            if len(self._active_jobs_locked(record)) >= profile.max_jobs_per_lease:
                raise AdapterError(429, "job_quota_exceeded", "active job quota has been reached")
            sandbox = self._sandbox(record)
            prepared = sandbox.commands.run(f"mkdir -p -- {shlex.quote(root)}", timeout=30)
            if prepared.exit_code != 0:
                raise RuntimeError("failed to prepare asynchronous job directory")
            sandbox.files.write(
                script_path,
                "#!/bin/bash\nset +e\ncd -- " + shlex.quote(cwd) + "\n" + command + "\n",
            )
            wrapper = (
                f"chmod 700 -- {shlex.quote(script_path)} && "
                "{ nohup setsid /bin/sh -c "
                + shlex.quote(
                    "timeout --signal=TERM --kill-after=5s "
                    f"{profile.max_command_seconds} /bin/bash {shlex.quote(script_path)} "
                    f">{shlex.quote(stdout_path)} 2>{shlex.quote(stderr_path)}; "
                    f"printf '%s' $? >{shlex.quote(exit_path)}"
                )
                + " </dev/null >/dev/null 2>&1 & echo $!; }"
            )
            launch = sandbox.commands.run(wrapper, timeout=30)
            if launch.exit_code != 0:
                raise RuntimeError("failed to launch asynchronous job")
            try:
                pid = int((launch.stdout or "").strip().splitlines()[-1])
            except (ValueError, IndexError) as error:
                raise RuntimeError("sandbox did not return a job PID") from error
            job = JobRecord(
                job_ref=job_ref,
                lease_ref=lease_ref,
                tenant_id=record.tenant_id,
                command_sha256=_digest(command, 16),
                pid=pid,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                exit_path=exit_path,
                backend_id=record.backend_id,
            )
            self.state.put_job(job)
            self._touch(record, "running")
        self._audit(
            record,
            "job_start",
            request_id,
            "ok",
            started,
            job_ref=job_ref,
            command_sha256=job.command_sha256,
        )
        self._refresh_gauges()
        return {
            "executor": "cubesandbox-microvm",
            "sandbox_ref": record.sandbox_ref,
            "request_id": request_id,
            "job_ref": job_ref,
            "state": "running",
        }

    def job_status(self, job_ref: str, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        job, record = self._job(job_ref, auth)
        self._refresh_job(job, record)
        return self._job_result(job, record)

    def job_output(
        self,
        job_ref: str,
        body: Optional[Dict[str, Any]] = None,
        auth: Optional[AuthContext] = None,
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        body = body or {}
        job, record = self._job(job_ref, auth)
        self._refresh_job(job, record)
        offset = body.get("offset", 0)
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise AdapterError(400, "invalid_offset", "offset must be a non-negative integer")
        maximum = body.get("max_bytes", MAX_OUTPUT_BYTES)
        if not isinstance(maximum, int) or maximum < 1:
            raise AdapterError(400, "invalid_limit", "max_bytes must be positive")
        maximum = min(maximum, MAX_JOB_OUTPUT_BYTES)
        stdout = self._read_job_file(record, job.stdout_path)
        stderr = self._read_job_file(record, job.stderr_path)
        combined = json.dumps({"stdout": stdout, "stderr": stderr}, ensure_ascii=False).encode(
            "utf-8"
        )
        chunk = combined[offset : offset + maximum]
        return {
            **self._job_result(job, record),
            "offset": offset,
            "next_offset": offset + len(chunk),
            "eof": offset + len(chunk) >= len(combined)
            and job.state not in {"running", "starting"},
            "data": chunk.decode("utf-8", errors="replace"),
            "encoding": "json-fragment",
        }

    def iter_job_events(
        self,
        job_ref: str,
        auth: AuthContext,
        *,
        interval: float = 0.5,
        timeout: float = 300,
    ) -> Iterator[Dict[str, Any]]:
        deadline = time.monotonic() + timeout
        last_stdout = ""
        last_stderr = ""
        while time.monotonic() < deadline:
            job, record = self._job(job_ref, auth)
            self._refresh_job(job, record)
            stdout = self._read_job_file(record, job.stdout_path)
            stderr = self._read_job_file(record, job.stderr_path)
            if stdout != last_stdout or stderr != last_stderr:
                yield {
                    "event": "output",
                    "data": {
                        "stdout": stdout[len(last_stdout) :],
                        "stderr": stderr[len(last_stderr) :],
                    },
                }
                last_stdout = stdout
                last_stderr = stderr
            yield {"event": "status", "data": self._job_result(job, record)}
            if job.state not in {"running", "starting"}:
                return
            time.sleep(interval)
        yield {"event": "timeout", "data": {"job_ref": job_ref}}

    def job_cancel(
        self,
        job_ref: str,
        body: Optional[Dict[str, Any]] = None,
        auth: Optional[AuthContext] = None,
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        body = body or {}
        job, record = self._job(job_ref, auth)
        request_id = _request_id(body.get("request_id"))
        started = time.perf_counter()
        with self._lease_lock(record):
            self._refresh_job_locked(job, record)
            if job.state not in {"running", "starting"}:
                self._audit(
                    record,
                    "job_cancel",
                    request_id,
                    "ok",
                    started,
                    job_ref=job.job_ref,
                    already_finished=True,
                )
                return self._job_result(job, record)
            sandbox = self._sandbox(record)
            command = (
                f"kill -TERM -- -{job.pid} 2>/dev/null || true; "
                f"sleep 1; kill -KILL -- -{job.pid} 2>/dev/null || true"
            )
            sandbox.commands.run(command, timeout=10)
            job.cancelled = True
            job.state = "cancelled"
            job.updated_at = time.time()
            self.state.put_job(job)
            self._touch(record, "running")
        self._audit(
            record,
            "job_cancel",
            request_id,
            "ok",
            started,
            job_ref=job.job_ref,
        )
        self._refresh_gauges()
        return self._job_result(job, record)

    # Interactive PTYs ----------------------------------------------

    def pty_create(
        self, lease_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        record = self._lease(lease_ref, auth)
        rows = self._pty_dimension(body.get("rows", 24), "rows")
        cols = self._pty_dimension(body.get("cols", 80), "cols")
        cwd = _safe_path(body.get("cwd", "/workspace"))
        request_id = _request_id(body.get("request_id"))
        profile = self.profiles[record.profile]
        pty_ref = f"pty_{uuid.uuid4().hex[:20]}"
        started = time.perf_counter()
        with self._lease_lock(record):
            if len(self._active_jobs_locked(record)) >= profile.max_jobs_per_lease:
                raise AdapterError(429, "job_quota_exceeded", "active job quota has been reached")
            handle = self._sandbox(record).pty.create(
                PtySize(rows=rows, cols=cols), cwd=cwd, timeout=None
            )
            pid = int(handle.pid)
            handle.disconnect()
            pty = JobRecord(
                job_ref=pty_ref,
                lease_ref=lease_ref,
                tenant_id=record.tenant_id,
                command_sha256="pty",
                pid=pid,
                stdout_path="",
                stderr_path="",
                exit_path="",
                backend_id=record.backend_id,
            )
            self.state.put_job(pty)
            self._touch(record, "running")
        self._audit(record, "pty_create", request_id, "ok", started, pty_ref=pty_ref)
        self._refresh_gauges()
        return {**self._pty_result(pty, record), "request_id": request_id}

    def pty_status(self, pty_ref: str, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        pty, record = self._pty(pty_ref, auth)
        self._refresh_pty(pty, record)
        return self._pty_result(pty, record)

    def pty_input(
        self, pty_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        pty, record = self._pty(pty_ref, auth)
        data = _bounded_string(body, "data", MAX_FILE_BYTES)
        request_id = _request_id(body.get("request_id"))
        started = time.perf_counter()
        with self._lease_lock(record):
            self._sandbox(record).pty.send_stdin(pty.pid, data, request_timeout=30)
            self._touch(record, "running")
        self._audit(
            record,
            "pty_input",
            request_id,
            "ok",
            started,
            pty_ref=pty_ref,
            bytes=len(data.encode("utf-8")),
        )
        return {**self._pty_result(pty, record), "request_id": request_id}

    def pty_resize(
        self, pty_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        pty, record = self._pty(pty_ref, auth)
        rows = self._pty_dimension(body.get("rows"), "rows")
        cols = self._pty_dimension(body.get("cols"), "cols")
        request_id = _request_id(body.get("request_id"))
        started = time.perf_counter()
        with self._lease_lock(record):
            self._sandbox(record).pty.resize(
                pty.pid, PtySize(rows=rows, cols=cols), request_timeout=30
            )
            self._touch(record, "running")
        self._audit(record, "pty_resize", request_id, "ok", started, pty_ref=pty_ref)
        return {
            **self._pty_result(pty, record),
            "request_id": request_id,
            "rows": rows,
            "cols": cols,
        }

    def pty_kill(
        self,
        pty_ref: str,
        body: Optional[Dict[str, Any]] = None,
        auth: Optional[AuthContext] = None,
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        body = body or {}
        pty, record = self._pty(pty_ref, auth)
        request_id = _request_id(body.get("request_id"))
        started = time.perf_counter()
        with self._lease_lock(record):
            self._refresh_pty_locked(pty, record)
            if pty.state not in {"running", "starting"}:
                self._audit(
                    record,
                    "pty_kill",
                    request_id,
                    "ok",
                    started,
                    pty_ref=pty_ref,
                    already_finished=True,
                )
                return {**self._pty_result(pty, record), "request_id": request_id}
            killed = self._sandbox(record).pty.kill(pty.pid, request_timeout=30)
            pty.cancelled = bool(killed)
            pty.state = "cancelled" if killed else "exited"
            pty.updated_at = time.time()
            self.state.put_job(pty)
            self._touch(record, "running")
        self._audit(record, "pty_kill", request_id, "ok", started, pty_ref=pty_ref)
        self._refresh_gauges()
        return {**self._pty_result(pty, record), "request_id": request_id}

    def iter_pty_events(
        self,
        pty_ref: str,
        auth: AuthContext,
        *,
        timeout: float = 300,
    ) -> Iterator[Dict[str, Any]]:
        pty, record = self._pty(pty_ref, auth)
        with self.state.lock(f"pty-stream:{pty_ref}", max(60, int(timeout) + 30)):
            handle = self._sandbox(record).pty.connect(pty.pid, timeout=timeout)
            try:
                yield {"event": "status", "data": self._pty_result(pty, record)}
                for chunk in handle:
                    yield {
                        "event": "output",
                        "data": {
                            "content_base64": base64.b64encode(chunk).decode("ascii"),
                            "encoding": "base64",
                        },
                    }
                pty.exit_code = handle.exit_code
                pty.state = "succeeded" if handle.exit_code == 0 else "failed"
                pty.updated_at = time.time()
                self.state.put_job(pty)
                self._refresh_gauges()
                yield {"event": "status", "data": self._pty_result(pty, record)}
            finally:
                handle.disconnect()

    # Checkpoints, rollback, and fork --------------------------------

    def checkpoint_create(
        self, lease_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        record = self._lease(lease_ref, auth)
        profile = self.profiles[record.profile]
        self._require_checkpoints(profile, record)
        name = body.get("name")
        if name is not None:
            name = _required_string(body, "name", 128)
        mode = body.get("mode", "full")
        if mode not in ("full", "fs-only"):
            raise AdapterError(400, "invalid_checkpoint_mode", "mode must be full or fs-only")
        ttl_seconds = self._resolve_checkpoint_ttl(profile, body)
        request_id = _request_id(body.get("request_id"))
        started = time.perf_counter()
        with self._lease_lock(record, max(180, self.config.lock_ttl_seconds)):
            snapshot_kwargs: Dict[str, Any] = {}
            if mode == "fs-only":
                snapshot_kwargs["mode"] = "fs-only"
            if ttl_seconds is not None:
                snapshot_kwargs["ttl_seconds"] = ttl_seconds
            snapshot = self._sandbox(record).create_snapshot(name=name, **snapshot_kwargs)
            if mode == "fs-only" and getattr(snapshot, "mode", None) != "fs-only":
                self._snapshot_deleter(str(snapshot.snapshot_id), **self._backend(record).kwargs())
                raise AdapterError(
                    409,
                    "checkpoint_mode_mismatch",
                    "backend did not confirm an fs-only snapshot; the returned snapshot was deleted",
                )
            expires_at = getattr(snapshot, "expires_at", None)
            checkpoint = CheckpointRecord(
                checkpoint_ref=f"checkpoint_{uuid.uuid4().hex[:20]}",
                backend_id=record.backend_id,
                lease_ref=record.lease_ref,
                tenant_id=record.tenant_id,
                snapshot_id=str(snapshot.snapshot_id),
                name=name,
                mode=mode,
                ttl_seconds=ttl_seconds,
                expires_at=str(expires_at) if expires_at else None,
            )
            self.state.put_checkpoint(checkpoint)
            self._touch(record, "running")
        audit_extra: Dict[str, Any] = {"checkpoint_ref": checkpoint.checkpoint_ref, "mode": mode}
        if ttl_seconds is not None:
            audit_extra["ttl_seconds"] = ttl_seconds
        self._audit(
            record,
            "checkpoint_create",
            request_id,
            "ok",
            started,
            **audit_extra,
        )
        return self._checkpoint_result(checkpoint, record, request_id)

    def checkpoint_list(self, lease_ref: str, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        record = self._lease(lease_ref, auth)
        return {
            "executor": "cubesandbox-microvm",
            "sandbox_ref": record.sandbox_ref,
            "checkpoints": [
                self._checkpoint_result(item, record, None)
                for item in sorted(
                    self.state.list_checkpoints(lease_ref),
                    key=lambda value: value.created_at,
                    reverse=True,
                )
            ],
        }

    def checkpoint_rollback(
        self,
        lease_ref: str,
        checkpoint_ref: str,
        body: Dict[str, Any],
        auth: Optional[AuthContext] = None,
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        record = self._lease(lease_ref, auth)
        profile = self.profiles[record.profile]
        self._require_checkpoints(profile, record)
        checkpoint = self._checkpoint(checkpoint_ref, record, auth)
        if checkpoint.mode == "fs-only":
            raise AdapterError(
                409,
                "checkpoint_rollback_unsupported",
                "fs-only checkpoints cannot roll back a running sandbox; fork a new lease instead",
            )
        request_id = _request_id(body.get("request_id"))
        started = time.perf_counter()
        with self._lease_lock(record, max(180, self.config.lock_ttl_seconds)):
            self._sandbox(record).rollback(checkpoint.snapshot_id)
            self._touch(record, "running")
        self._audit(
            record,
            "checkpoint_rollback",
            request_id,
            "ok",
            started,
            checkpoint_ref=checkpoint_ref,
        )
        return {
            "executor": "cubesandbox-microvm",
            "sandbox_ref": record.sandbox_ref,
            "request_id": request_id,
            "checkpoint_ref": checkpoint_ref,
            "state": "running",
        }

    def checkpoint_delete(
        self,
        lease_ref: str,
        checkpoint_ref: str,
        body: Dict[str, Any],
        auth: Optional[AuthContext] = None,
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        record = self._lease(lease_ref, auth)
        checkpoint = self._checkpoint(checkpoint_ref, record, auth)
        request_id = _request_id(body.get("request_id"))
        started = time.perf_counter()
        with self._lease_lock(record):
            self._snapshot_deleter(checkpoint.snapshot_id, **self._backend(record).kwargs())
            self.state.delete_checkpoint(checkpoint)
        self._audit(
            record,
            "checkpoint_delete",
            request_id,
            "ok",
            started,
            checkpoint_ref=checkpoint_ref,
        )
        return {
            "executor": "cubesandbox-microvm",
            "sandbox_ref": record.sandbox_ref,
            "request_id": request_id,
            "checkpoint_ref": checkpoint_ref,
            "deleted": True,
        }

    def checkpoint_fork(
        self,
        lease_ref: str,
        checkpoint_ref: str,
        body: Dict[str, Any],
        auth: Optional[AuthContext] = None,
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        source = self._lease(lease_ref, auth)
        profile = self.profiles[source.profile]
        self._require_checkpoints(profile, source)
        checkpoint = self._checkpoint(checkpoint_ref, source, auth)
        request_id = _request_id(body.get("request_id"))
        branch = body.get("branch", uuid.uuid4().hex)
        if not isinstance(branch, str) or not branch or len(branch.encode("utf-8")) > 128:
            raise AdapterError(400, "invalid_branch", "branch must be a short string")
        session_hash = hmac.new(
            self.config.session_hmac_key.encode("utf-8"),
            f"{source.session_hash}\0fork\0{branch}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:24]
        started = time.perf_counter()
        with self.state.lock(
            f"session:{source.tenant_id}:{source.runtime}:{session_hash}",
            self.config.lock_ttl_seconds,
        ):
            existing_ref = self.state.get_session(source.tenant_id, source.runtime, session_hash)
            existing = self.state.get_lease(existing_ref) if existing_ref else None
            if existing and existing.state != "released":
                self._audit(
                    source,
                    "checkpoint_fork",
                    request_id,
                    "ok",
                    started,
                    checkpoint_ref=checkpoint_ref,
                    fork_lease_ref=existing.lease_ref,
                    reused=True,
                )
                return {
                    **self._lease_result(existing, reused=True),
                    "request_id": request_id,
                    "checkpoint_ref": checkpoint_ref,
                }
            active = [
                item
                for item in self.state.list_leases(source.tenant_id)
                if item.state != "released"
            ]
            if len(active) >= profile.max_active_leases_per_tenant:
                raise AdapterError(
                    429,
                    "lease_quota_exceeded",
                    "tenant active lease quota has been reached",
                )
            cpu_count, memory_mb, rootfs_size = self._resolve_resource_request(
                profile, body, apply_defaults=False
            )
            if checkpoint.mode == "fs-only" and rootfs_size is not None:
                raise AdapterError(
                    409,
                    "checkpoint_rootfs_resize_unsupported",
                    "rootfs_size expansion is not supported when forking an fs-only checkpoint",
                )
            fork_create_args: Dict[str, Any] = {
                "template": checkpoint.snapshot_id,
                "timeout": profile.sandbox_timeout_seconds,
                "lifecycle": profile.lifecycle,
                "allow_internet_access": profile.allow_internet_access,
                "network": profile.network,
                "metadata": {
                    "runtime": source.runtime,
                    "purpose": "agent-adapter-fork",
                    "tenant": _digest(source.tenant_id, 16),
                    "session": session_hash,
                    "policy": profile.name,
                    "checkpoint": checkpoint.checkpoint_ref,
                },
            }
            if profile.distribution_scope:
                fork_create_args["distribution_scope"] = list(profile.distribution_scope)
            if cpu_count is not None:
                fork_create_args["cpu_count"] = cpu_count
            if memory_mb is not None:
                fork_create_args["memory_mb"] = memory_mb
            if rootfs_size is not None:
                fork_create_args["rootfs_size"] = rootfs_size
            fork_create_args.update(self._backend(source).kwargs())
            sandbox = self._sandbox_factory(**fork_create_args)
            forked = LeaseRecord(
                lease_ref=f"lease_{uuid.uuid4().hex[:20]}",
                tenant_id=source.tenant_id,
                runtime=source.runtime,
                session_hash=session_hash,
                profile=source.profile,
                sandbox_id=str(sandbox.sandbox_id),
                sandbox_ref=str(sandbox.sandbox_id)[:8],
                traffic_access_token=getattr(sandbox, "traffic_access_token", None),
                backend_id=source.backend_id,
                backend_fingerprint=source.backend_fingerprint,
                template_version=source.template_version,
                cpu_count=cpu_count if cpu_count is not None else source.cpu_count,
                memory_mb=memory_mb if memory_mb is not None else source.memory_mb,
                rootfs_size=rootfs_size if rootfs_size is not None else source.rootfs_size,
            )
            self.state.put_lease(forked)
            with self._handles_lock:
                self._handles[forked.lease_ref] = sandbox
        self._audit(
            source,
            "checkpoint_fork",
            request_id,
            "ok",
            started,
            checkpoint_ref=checkpoint_ref,
            fork_lease_ref=forked.lease_ref,
        )
        self._refresh_gauges()
        return {
            **self._lease_result(forked, reused=False),
            "request_id": request_id,
            "checkpoint_ref": checkpoint_ref,
        }

    # Live volume hot-attach (CubeSandbox v0.9+) ---------------------

    def volume_attach(
        self,
        lease_ref: str,
        body: Dict[str, Any],
        auth: Optional[AuthContext] = None,
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        record = self._lease(lease_ref, auth)
        profile = self.profiles[record.profile]
        alias = _required_string(body, "volume", 64)
        entry = next((item for item in profile.attachable_volumes if item.name == alias), None)
        if entry is None:
            raise AdapterError(403, "volume_denied", "volume is not allowed by profile")
        requested_ro = body.get("read_only")
        if requested_ro is not None and not isinstance(requested_ro, bool):
            raise AdapterError(400, "invalid_read_only", "read_only must be a boolean")
        if entry.read_only and requested_ro is False:
            raise AdapterError(
                403,
                "volume_read_only_required",
                "profile requires this volume to be mounted read-only",
            )
        effective_read_only = entry.read_only if requested_ro is None else requested_ro
        request_id = _request_id(body.get("request_id"))
        started = time.perf_counter()
        with self._lease_lock(record, max(120, self.config.lock_ttl_seconds)):
            if any(
                item.get("name") == entry.name or item.get("mount_path") == entry.mount_path
                for item in record.attached_volumes
            ):
                raise AdapterError(
                    409,
                    "volume_already_attached",
                    "volume or mount path is already attached to this lease",
                )
            sandbox = self._sandbox(record)
            attach_fn = getattr(sandbox, "attach_volume", None)
            if not callable(attach_fn):
                raise AdapterError(
                    501,
                    "volume_hot_attach_unsupported",
                    "installed CubeSandbox SDK does not support live volume hot-attach",
                )
            try:
                attach_fn(entry.volume_id, entry.mount_path, read_only=effective_read_only)
            except SandboxNotFoundError as error:
                raise AdapterError(
                    410, "sandbox_expired", "sandbox no longer exists; acquire a new lease"
                ) from error
            attachment = {
                "name": entry.name,
                "mount_path": entry.mount_path,
                "read_only": effective_read_only,
            }
            record.attached_volumes = [*record.attached_volumes, attachment]
            self._touch(record, "running")
        self._audit(
            record,
            "volume_attach",
            request_id,
            "ok",
            started,
            volume_alias=entry.name,
            mount_path=entry.mount_path,
            read_only=effective_read_only,
        )
        return {
            "executor": "cubesandbox-microvm",
            "lease_ref": record.lease_ref,
            "sandbox_ref": record.sandbox_ref,
            "request_id": request_id,
            "volume": attachment,
            "attached_volumes": list(record.attached_volumes),
        }

    # Approved trusted tasks ---------------------------------------

    def list_task_templates(self, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "task:plan")
        return {
            "task_templates": [
                template.public_contract()
                for template in self.task_templates.values()
                if auth.permits_task_template(template.name)
                and auth.permits_profile(template.profile)
            ]
        }

    def task_plan(self, body: Dict[str, Any], auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "task:plan")
        template_name = _required_string(body, "template", 63)
        template = self.task_templates.get(template_name)
        if template is None or not auth.permits_task_template(template_name):
            raise AdapterError(403, "task_template_denied", "task template is not available")
        if not auth.permits_profile(template.profile):
            raise AdapterError(403, "profile_denied", "task profile is not allowed")
        try:
            parameters = template.validate_parameters(body.get("parameters"))
            command = template.render_command(parameters)
        except ValueError as error:
            raise AdapterError(400, "invalid_parameters", str(error)) from error
        if len(command.encode("utf-8")) > MAX_COMMAND_BYTES:
            raise AdapterError(413, "value_too_large", "rendered task command is too large")
        parameter_bytes = json.dumps(parameters, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        if len(parameter_bytes) > MAX_FILE_BYTES:
            raise AdapterError(413, "value_too_large", "task parameters are too large")
        now = time.time()
        plan = TaskPlanRecord(
            plan_ref=f"plan_{uuid.uuid4().hex[:20]}",
            tenant_id=auth.tenant_id,
            requester_hash=self._identity_hash(auth),
            template_name=template.name,
            template_digest=template.digest,
            parameters=parameters,
            parameters_sha256=self._json_digest(parameters),
            command_sha256=hashlib.sha256(command.encode("utf-8")).hexdigest(),
            state="pending_approval" if template.approval_required else "ready",
            approval_required=template.approval_required,
            created_at=now,
            expires_at=now + template.plan_ttl_seconds,
            backend_id=self.profiles[template.profile].backend_id,
            runtime_policy_sha256=self._runtime_policy_digest(template.profile),
        )
        self.state.put_task_plan(plan)
        request_id = _request_id(body.get("request_id"))
        self._audit_task(
            auth,
            "task_plan",
            request_id,
            "ok",
            template,
            plan_ref=plan.plan_ref,
            parameters_sha256=plan.parameters_sha256,
            command_sha256=plan.command_sha256,
        )
        return self._task_plan_result(plan)

    def task_approve(
        self,
        plan_ref: str,
        body: Dict[str, Any],
        auth: Optional[AuthContext] = None,
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "task:approve")
        if not auth.can_approve_tasks:
            raise AdapterError(403, "approver_required", "approver role required")
        decision = body.get("decision", "approve")
        if decision not in {"approve", "deny"}:
            raise AdapterError(400, "invalid_decision", "decision must be approve or deny")
        reason = body.get("reason")
        if reason is not None:
            reason = _bounded_string(body, "reason", 1024)
        request_id = _request_id(body.get("request_id"))
        with self.state.lock(f"task-plan:{plan_ref}", self.config.lock_ttl_seconds):
            plan = self._task_plan(plan_ref, auth)
            template = self._task_template_for_plan(plan, auth)
            self._expire_plan(plan)
            if plan.state != "pending_approval":
                raise AdapterError(409, "plan_not_pending", "task plan is not pending approval")
            approver_hash = self._identity_hash(auth)
            if approver_hash == plan.requester_hash and not auth.is_admin:
                raise AdapterError(
                    403,
                    "self_approval_denied",
                    "the requesting identity cannot approve its own task",
                )
            if decision == "approve":
                plan.state = "approved"
                plan.approved_at = time.time()
                plan.approved_by_hash = approver_hash
            else:
                plan.state = "denied"
                plan.denial_reason_sha256 = (
                    hashlib.sha256(reason.encode("utf-8")).hexdigest() if reason else None
                )
            if self.audit.journal is not None:
                self._audit_task(
                    auth,
                    "task_approval_decision",
                    request_id,
                    "authorized",
                    template,
                    plan_ref=plan.plan_ref,
                    decision=decision,
                    parameters_sha256=plan.parameters_sha256,
                    command_sha256=plan.command_sha256,
                )
            self.state.put_task_plan(plan)
        self._audit_task(
            auth,
            "task_approve" if decision == "approve" else "task_deny",
            request_id,
            "ok",
            template,
            plan_ref=plan.plan_ref,
            reason_sha256=plan.denial_reason_sha256,
        )
        return self._task_plan_result(plan)

    def task_plan_status(self, plan_ref: str, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "task:approve" if auth.can_approve_tasks else "task:status")
        plan = self._task_plan(plan_ref, auth)
        template = self._task_template_for_plan(plan, auth)
        self._expire_plan(plan)
        result = self._task_plan_result(plan)
        result["contract"] = template.public_contract()
        if auth.can_approve_tasks:
            result["parameters"] = plan.parameters
            result["execution_contract"] = {
                "command": template.render_command(plan.parameters),
                "cwd": template.cwd,
                "backend_id": plan.backend_id,
                "profile": template.profile,
            }
        return result

    def task_submit(
        self,
        plan_ref: str,
        body: Dict[str, Any],
        auth: Optional[AuthContext] = None,
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "task:submit")
        request_id = _request_id(body.get("request_id"))
        with self.state.lock(f"task-plan:{plan_ref}", self.config.lock_ttl_seconds):
            plan = self._task_plan(plan_ref, auth)
            template = self._task_template_for_plan(plan, auth)
            self._expire_plan(plan)
            if self._identity_hash(auth) != plan.requester_hash and not auth.is_admin:
                raise AdapterError(404, "task_plan_not_found", "task plan was not found")
            if plan.submitted_task_ref:
                existing = self.state.get_task(plan.submitted_task_ref)
                if existing is not None:
                    return self._task_result_value(existing)
            allowed_states = {"approved"} if plan.approval_required else {"ready"}
            if plan.state not in allowed_states:
                raise AdapterError(409, "plan_not_approved", "task plan is not approved")
            task = TaskRecord(
                task_ref=f"task_{uuid.uuid4().hex[:20]}",
                plan_ref=plan.plan_ref,
                tenant_id=plan.tenant_id,
                requester_hash=plan.requester_hash,
                template_name=plan.template_name,
                template_digest=plan.template_digest,
                profile=template.profile,
                backend_id=plan.backend_id,
            )
            if self.audit.journal is not None:
                self._audit_task(
                    auth,
                    "task_execution_authorized",
                    request_id,
                    "authorized",
                    template,
                    plan_ref=plan.plan_ref,
                    task_ref=task.task_ref,
                    parameters_sha256=plan.parameters_sha256,
                    command_sha256=plan.command_sha256,
                    approver_hash=plan.approved_by_hash,
                )
            plan.submitted_task_ref = task.task_ref
            plan.state = "submitted"
            self.state.put_task(task)
            self.state.put_task_plan(plan)

        command = template.render_command(plan.parameters)
        lease_ref: Optional[str] = None
        try:
            lease = self.acquire(
                {
                    "runtime": "mcp",
                    "session_key": "trusted-task:" + task.task_ref,
                    "profile": template.profile,
                    "request_id": request_id,
                },
                auth,
            )
            lease_ref = lease["lease_ref"]
            task.lease_ref = lease_ref
            task.updated_at = time.time()
            self.state.put_task(task)
            job = self.job_start(
                lease_ref,
                {
                    "command": command,
                    "cwd": template.cwd,
                    "request_id": request_id,
                },
                auth,
            )
            task.lease_ref = lease_ref
            task.job_ref = job["job_ref"]
            task.state = "running"
            task.updated_at = time.time()
            self.state.put_task(task)
        except Exception as error:
            if lease_ref:
                try:
                    self.release(lease_ref, {"action": "kill"}, auth)
                    task.cleanup_status = "verified"
                except Exception:
                    task.cleanup_status = "pending"
            task.state = "setup_failed"
            task.last_error = type(error).__name__
            task.updated_at = time.time()
            self.state.put_task(task)
            self._audit_task(
                auth,
                "task_submit",
                request_id,
                "error",
                template,
                plan_ref=plan.plan_ref,
                task_ref=task.task_ref,
                error_type=type(error).__name__,
            )
            raise
        self._audit_task(
            auth,
            "task_submit",
            request_id,
            "ok",
            template,
            plan_ref=plan.plan_ref,
            task_ref=task.task_ref,
        )
        return self._task_result_value(task)

    def task_status(self, task_ref: str, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "task:status")
        task = self._task(task_ref, auth)
        if task.state in {"running", "unknown"} and task.job_ref:
            try:
                job, record = self._job(task.job_ref, auth)
                self._refresh_job(job, record)
                task.state = "unknown" if job.last_observation == "unknown" else job.state
                task.updated_at = time.time()
                self.state.put_task(task)
            except AdapterError:
                task.state = "orphaned"
                task.last_error = "JobNotFound"
                task.updated_at = time.time()
                self.state.put_task(task)
        return self._task_result_value(task)

    def task_result(self, task_ref: str, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "task:result")
        return self._finalize_task(task_ref, auth)

    def task_cancel(
        self,
        task_ref: str,
        body: Dict[str, Any],
        auth: Optional[AuthContext] = None,
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "task:cancel")
        task = self._task(task_ref, auth)
        if task.receipt:
            return self._task_result_value(task)
        if task.state == "running" and task.job_ref:
            self.job_cancel(task.job_ref, body, auth)
            task.state = "cancelled"
            task.updated_at = time.time()
            self.state.put_task(task)
        return self._finalize_task(task_ref, auth)

    def task_receipt(self, task_ref: str, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "task:receipt")
        task = self._task(task_ref, auth)
        if task.receipt is None:
            raise AdapterError(
                409, "receipt_not_ready", "finalize the completed task before reading its receipt"
            )
        return {"task_ref": task.task_ref, "receipt": task.receipt}

    # Health, metrics, and administration ----------------------------

    def discover(self, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "lease:discover")
        return {
            "profiles": [
                {
                    "name": profile.name,
                    "backend_id": profile.backend_id,
                    "template_version": self.template_presets[profile.template_preset].version
                    if profile.template_preset
                    else None,
                    "models": list(self.template_presets[profile.template_preset].models)
                    if profile.template_preset
                    else [],
                    "mcp_enabled": bool(profile.mcp_policy),
                    "keepalive_enabled": profile.keepalive_enabled,
                    "allowed_runtimes": [
                        runtime for runtime in profile.allowed_runtimes
                        if auth.permits_runtime(runtime)
                    ],
                    "capabilities": {
                        "execute": "available" if auth.permits_action("exec:run") else "not_allowed",
                        "checkpoint": (
                            "not_allowed" if not auth.permits_action("checkpoint:create")
                            else "available" if profile.checkpoints_enabled else "disabled"
                        ),
                        "dynamic_resources": (
                            "available"
                            if (
                                profile.max_cpu_count is not None
                                or profile.max_memory_mb is not None
                                or profile.max_rootfs_size is not None
                            )
                            else "disabled"
                        ),
                        "volume_hot_attach": (
                            "not_allowed"
                            if not auth.permits_action("volume:attach")
                            else "available"
                            if profile.attachable_volumes
                            else "disabled"
                        ),
                        "cross_node_restore": "not_verified",
                        "persistent_artifacts": "not_verified",
                        "interactive_terminal": "available" if auth.permits_action("pty:create") else "not_allowed",
                        "mcp": "available" if profile.mcp_policy and auth.permits_action("mcp:call") else "not_allowed" if not auth.permits_action("mcp:call") else "disabled",
                    },
                    **(
                        {
                            "resource_limits": {
                                k: v
                                for k, v in {
                                    "default_cpu_count": profile.default_cpu_count,
                                    "max_cpu_count": profile.max_cpu_count,
                                    "default_memory_mb": profile.default_memory_mb,
                                    "max_memory_mb": profile.max_memory_mb,
                                    "default_rootfs_size": profile.default_rootfs_size,
                                    "max_rootfs_size": profile.max_rootfs_size,
                                }.items()
                                if v is not None
                            }
                        }
                        if any(
                            v is not None
                            for v in (
                                profile.default_cpu_count,
                                profile.max_cpu_count,
                                profile.default_memory_mb,
                                profile.max_memory_mb,
                                profile.default_rootfs_size,
                                profile.max_rootfs_size,
                            )
                        )
                        else {}
                    ),
                    **(
                        {
                            "attachable_volumes": [
                                {
                                    "name": item.name,
                                    "mount_path": item.mount_path,
                                    "read_only": item.read_only,
                                }
                                for item in profile.attachable_volumes
                            ]
                        }
                        if profile.attachable_volumes
                        else {}
                    ),
                }
                for profile in self.profiles.values()
                if auth.permits_profile(profile.name)
            ]
        }

    def doctor(self, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        """Report only authorized profiles and redact backend addresses and templates."""
        auth = auth or _default_auth()
        self.authorize(auth, "lease:discover")
        discovery = self.discover(auth)
        _, readiness = self.readiness()
        checks = readiness.get("checks", {})
        profiles = []
        for item in discovery["profiles"]:
            profile = self.profiles[item["name"]]
            backend_id = profile.backend_id
            template_key = (
                f"template:{profile.template}" if backend_id == "default"
                else f"template:{backend_id}:{profile.template}"
            )
            proxy_key = "cube_proxy" if backend_id == "default" else f"cube_proxy:{backend_id}"
            profiles.append({
                "name": profile.name,
                "backend_id": backend_id,
                "allowed_runtimes": item["allowed_runtimes"],
                "template": checks.get(template_key, "unknown"),
                "proxy": checks.get(proxy_key, "not_checked"),
                "backend": readiness.get("backends", {}).get(backend_id, "unknown"),
                "capabilities": item["capabilities"],
            })
        return {
            "authenticated": True,
            "state": checks.get("state", "unknown"),
            "audit": checks.get("audit", "not_configured" if self.audit.journal is None else "ok" if not self.audit.journal.failed else "reconciliation_required"),
            "audit_mode": self.config.audit_mode,
            "profiles": profiles,
        }

    def task_inventory(self, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "task:status")
        tasks = sorted(
            (task for task in self.state.list_tasks(None if auth.is_admin else auth.tenant_id)
             if auth.permits_profile(task.profile)
             and (auth.is_admin or task.requester_hash == self._identity_hash(auth))),
            key=lambda task: task.created_at, reverse=True,
        )[:500]
        items = []
        for task in tasks:
            value = self._task_result_value(task)
            value.pop("result", None)
            value.pop("receipt", None)
            items.append(value)
        return {"tasks": items}

    def mcp_list(self, lease_ref: str, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "mcp:list")
        record, policy = self._mcp_context(lease_ref, auth)
        # Operator schemas are authoritative, never upstream-generated schemas
        # or server instructions that could enlarge the client tool surface.
        return {
            "lease_ref": lease_ref,
            "backend_id": record.backend_id,
            "tools": [
                {"name": name, "inputSchema": schema} for name, schema in policy.tools.items()
            ],
        }

    def _mcp_context(self, lease_ref: str, auth: AuthContext) -> Tuple[Any, Any]:
        record = self._lease(lease_ref, auth)
        profile = self.profiles[record.profile]
        if not auth.permits_profile(profile.name) or not profile.mcp_policy:
            raise AdapterError(403, "mcp_denied", "MCP is not available for this profile")
        self._backend(record)
        policy = self.mcp_policies[profile.mcp_policy]
        if not record.mcp_gateway_token:
            raise AdapterError(409, "mcp_not_ready", "sandbox gateway token is unavailable")
        return record, policy

    def mcp_call(
        self, lease_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "mcp:call")
        record, policy = self._mcp_context(lease_ref, auth)
        name = body.get("name")
        try:
            arguments = policy.validate(name, body.get("arguments", {}))
        except ValueError as error:
            raise AdapterError(400, "mcp_request_denied", str(error)) from error
        started = time.perf_counter()
        with self._lease_lock(record):
            client = self._mcp_client_factory(
                self._backend(record),
                self._sandbox(record),
                record.mcp_gateway_token,
                record.traffic_access_token,
                policy,
            )
            try:
                client.initialize()
                result = client.request("tools/call", {"name": name, "arguments": arguments})
                result = {
                    key: value
                    for key, value in result.items()
                    if key in {"content", "structuredContent", "isError"}
                }
                encoded = json.dumps(result, ensure_ascii=False)
                if len(encoded.encode()) > policy.max_output_bytes:
                    raise RuntimeError("MCP result exceeds the policy limit")
                secrets = [
                    record.mcp_gateway_token,
                    record.traffic_access_token,
                    self._backend(record).api_key,
                ]
                secrets.extend(policy.secret_values())
                # Redact exact injected credentials before releasing the result.
                for secret in sorted((item for item in secrets if item), key=len, reverse=True):
                    encoded = encoded.replace(
                        json.dumps(secret, ensure_ascii=False)[1:-1], "[REDACTED]"
                    )
                result = json.loads(encoded)
                self._touch(record, "running")
            except Exception as error:
                raise AdapterError(
                    502,
                    "mcp_outcome_unknown",
                    "MCP outcome could not be confirmed; operator reconciliation may be required",
                ) from error
            finally:
                client.close()
        self._audit(
            record,
            "mcp_call",
            _request_id(body.get("request_id")),
            "ok",
            started,
            tool_name=name,
            arguments_sha256=self._json_digest(arguments),
        )
        return {"lease_ref": lease_ref, "backend_id": record.backend_id, "result": result}

    def lease_renew(
        self, lease_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "lease:renew")
        record = self._lease(lease_ref, auth)
        profile = self.profiles[record.profile]
        if not auth.permits_profile(profile.name) or not profile.keepalive_enabled:
            raise AdapterError(403, "renew_denied", "lease renewal is disabled by policy")
        with self._lease_lock(record):
            latest = self.state.get_lease(lease_ref)
            if latest is None:
                raise AdapterError(404, "lease_not_found", "lease was not found")
            remaining = int(latest.created_at + profile.max_keepalive_seconds - time.time())
            if remaining <= 0:
                raise AdapterError(409, "renew_limit_reached", "maximum lease lifetime reached")
            try:
                self._sandbox(latest).set_timeout(min(profile.sandbox_timeout_seconds, remaining))
            except SandboxNotFoundError as error:
                raise AdapterError(409, "sandbox_expired", "sandbox no longer exists") from error
            latest.last_renewed_at = time.time()
            self._touch(latest, "running")
        self._audit(
            latest, "lease_renew", _request_id(body.get("request_id")), "ok", time.perf_counter()
        )
        return {
            **self._lease_result(latest, reused=True),
            "maximum_expires_at": _timestamp(latest.created_at + profile.max_keepalive_seconds),
        }

    def job_resume(
        self, job_ref: str, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "job:output")
        job, record = self._job(job_ref, auth)
        self._refresh_job(job, record)
        maximum = body.get("max_bytes", MAX_OUTPUT_BYTES)
        if (
            isinstance(maximum, bool)
            or not isinstance(maximum, int)
            or not 1 <= maximum <= MAX_JOB_OUTPUT_BYTES
        ):
            raise AdapterError(400, "invalid_limit", "invalid log chunk size")
        result = {
            **self._job_result(job, record),
            "backend_id": record.backend_id,
            "restarted": False,
        }
        sandbox = self._sandbox(record)
        for stream, path in (("stdout", job.stdout_path), ("stderr", job.stderr_path)):
            offset = body.get(stream + "_offset", 0)
            if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 2**53:
                raise AdapterError(400, "invalid_offset", "invalid log cursor")
            # Read a byte range remotely, not the whole ever-growing log. Base64
            # preserves UTF-8 split boundaries and independent stream cursors.
            command = f"dd if={shlex.quote(path)} bs=1 skip={offset} count={maximum} status=none | base64 -w0"
            chunk = sandbox.commands.run("bash -o pipefail -c " + shlex.quote(command), timeout=30)
            if chunk.exit_code:
                raise AdapterError(409, "log_unavailable", "job log is unavailable")
            try:
                raw = base64.b64decode(chunk.stdout.strip(), validate=True)
            except ValueError as error:
                raise AdapterError(
                    409, "log_unavailable", "job log could not be decoded"
                ) from error
            if len(raw) > maximum:
                raise AdapterError(409, "log_unavailable", "job log chunk exceeded limit")
            result[stream] = {
                "data_base64": base64.b64encode(raw).decode(),
                "offset": offset,
                "next_offset": offset + len(raw),
                "eof": len(raw) < maximum and job.state not in {"running", "starting"},
            }
        return result

    def recover(self, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "lease:status")
        items = []
        for record in self.state.list_leases(None if auth.is_admin else auth.tenant_id):
            if not auth.permits_profile(record.profile):
                continue
            try:
                state = str(self._sandbox(record).get_info().get("state", "unknown"))
            except SandboxNotFoundError:
                state = "expired"
            except Exception:
                state = "unknown"
            items.append(
                {"lease_ref": record.lease_ref, "backend_id": record.backend_id, "state": state}
            )
        tasks = [
            self._task_result_value(task)
            for task in self.state.list_tasks(None if auth.is_admin else auth.tenant_id)
            if auth.permits_profile(task.profile)
            and (auth.is_admin or task.requester_hash == self._identity_hash(auth))
        ]
        return {
            "durable_state": self.state.durable,
            "leases": items,
            "tasks": tasks,
            "commands_restarted": 0,
            "note": "Inventory only; unknown or expired executions require operator review.",
        }

    def task_plans(self, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "task:approve" if auth.can_approve_tasks else "task:status")
        items = []
        for plan in self.state.list_task_plans(None if auth.is_admin else auth.tenant_id):
            template = self.task_templates.get(plan.template_name)
            if (
                not template
                or not auth.permits_profile(template.profile)
                or not auth.permits_task_template(template.name)
            ):
                continue
            if (
                auth.can_approve_tasks
                or auth.is_admin
                or plan.requester_hash == self._identity_hash(auth)
            ):
                value = self._task_plan_result(plan)
                if plan.expires_at <= time.time() and plan.state in {
                    "pending_approval",
                    "ready",
                    "approved",
                }:
                    value["state"] = "expired"
                items.append(value)
        return {"plans": sorted(items, key=lambda item: item["created_at"], reverse=True)[:500]}

    def audit_query(
        self, body: Dict[str, Any], auth: Optional[AuthContext] = None
    ) -> Dict[str, Any]:
        auth = auth or _default_auth()
        self.authorize(auth, "audit:read")
        if not auth.is_admin and not auth.can_approve_tasks and "auditor" not in auth.roles:
            raise AdapterError(403, "auditor_required", "auditor, approver or admin role required")
        if self.audit.journal is None:
            raise AdapterError(409, "durable_audit_required", "full history requires durable audit")
        limit, before = body.get("limit", 100), body.get("before")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise AdapterError(400, "invalid_limit", "limit must be 1..500")
        if before is not None and (
            isinstance(before, bool) or not isinstance(before, int) or before < 1
        ):
            raise AdapterError(400, "invalid_cursor", "invalid history cursor")
        filters: Dict[str, str] = {}
        for key in ("action", "operation_id", "lease_ref", "task_ref", "backend_id"):
            if key in body:
                filters[key] = _required_string(body, key, 128)
        if not auth.is_admin:
            filters["tenant_hash"] = _digest(auth.tenant_id, 16)
        return self.audit.journal.query(limit=limit, before=before, filters=filters)

    def health(self) -> Dict[str, Any]:
        return {
            "status": "ok",
            "version": VERSION,
            "state_backend": "durable" if self.state.durable else "memory",
            "audit_mode": self.config.audit_mode,
            "audit_ready": self.audit.journal is None or not self.audit.journal.failed,
        }

    def readiness(self, *, force: bool = False) -> Tuple[int, Dict[str, Any]]:
        if self.audit.journal is not None and self.audit.journal.failed:
            return 503, {"status": "not_ready", "checks": {"audit": "reconciliation_required"}}
        with self._readiness_lock:
            now = time.monotonic()
            if (
                not force
                and self._readiness.result is not None
                and now - self._readiness.checked_at < self.config.readiness_cache_seconds
            ):
                result = dict(self._readiness.result)
                return (200 if result["status"] == "ready" else 503, result)
            checks: Dict[str, Any] = {}
            checks["state"] = "ok" if self.state.health() else "error"
            backend_checks: Dict[str, list[bool]] = {}
            for backend_id, template in sorted(
                {(profile.backend_id, profile.template) for profile in self.profiles.values()}
            ):
                key = (
                    f"template:{template}"
                    if backend_id == "default"
                    else f"template:{backend_id}:{template}"
                )
                try:
                    info = self._template_checker(
                        template, **self.backends.get(backend_id).kwargs()
                    )
                    status_value = getattr(info, "status", None)
                    if status_value is None and isinstance(info, dict):
                        status_value = info.get("status")
                    status = str(status_value or "unknown")
                    checks[key] = status.lower()
                except Exception as error:
                    checks[key] = f"error:{type(error).__name__}"
                backend_checks.setdefault(backend_id, []).append(checks[key] == "ready")
            for backend_id in sorted({profile.backend_id for profile in self.profiles.values()}):
                backend = self.backends.get(backend_id)
                if not backend.proxy_host:
                    continue
                key = "cube_proxy" if backend_id == "default" else f"cube_proxy:{backend_id}"
                try:
                    with socket.create_connection(
                        (backend.proxy_host, backend.proxy_port), timeout=2
                    ):
                        checks[key] = "ok"
                except OSError:
                    checks[key] = "error"
                backend_checks[backend_id].append(checks[key] == "ok")
            availability = {
                name: "ready" if all(values) else "not_ready"
                for name, values in backend_checks.items()
            }
            good = checks.get("state") == "ok" and any(
                value == "ready" for value in availability.values()
            )
            result = {
                "status": "ready" if good else "not_ready",
                "version": VERSION,
                "checks": checks,
                "backends": availability,
                "degraded": any(value != "ready" for value in availability.values()),
            }
            self._readiness = ReadinessCache(checked_at=now, result=result)
            self.metrics.state_ready.set(1 if good else 0)
            return (200 if good else 503, result)

    def metrics_payload(self) -> bytes:
        self._refresh_gauges()
        self.audit.update_metrics()
        return self.metrics.render()

    def audit_html(self) -> str:
        if not self.config.audit_ui:
            raise AdapterError(404, "not_found", "audit UI is disabled")
        rows = list(reversed(self.audit.recent()))
        body = "".join(
            "<tr>"
            f"<td>{html.escape(str(row.get('ts', '')))}</td>"
            f"<td>{html.escape(str(row.get('runtime', '')))}</td>"
            f"<td>{html.escape(str(row.get('action', '')))}</td>"
            f"<td><code>{html.escape(str(row.get('sandbox_ref', '')))}</code></td>"
            f"<td><code>{html.escape(str(row.get('request_id', '')))}</code></td>"
            f"<td>{html.escape(str(row.get('outcome', '')))}</td>"
            f"<td>{html.escape(str(row.get('duration_ms', '')))} ms</td>"
            "</tr>"
            for row in rows
        )
        return f"""<!doctype html><html lang='en'><head><meta charset='utf-8'>
<meta name='viewport' content='width=device-width,initial-scale=1'>
<title>Cube Adapter Audit</title><style>
body{{font:14px system-ui;background:#f6f7fb;color:#172033;margin:0;padding:28px}}
table{{width:100%;border-collapse:collapse;background:#fff}}th,td{{padding:12px;border-bottom:1px solid #eee;text-align:left}}
</style></head><body><h1>Cube Adapter Audit</h1><p>Redacted events; no commands, output, tokens, or full Sandbox IDs.</p>
<table><thead><tr><th>Time</th><th>Runtime</th><th>Action</th><th>Sandbox</th><th>Request</th><th>Outcome</th><th>Duration</th></tr></thead><tbody>{body}</tbody></table></body></html>"""

    def force_gc(self, auth: Optional[AuthContext] = None) -> Dict[str, Any]:
        auth = auth or _default_auth()
        if not self.config.admin_enabled:
            raise AdapterError(404, "not_found", "route not found")
        if not auth.is_admin:
            raise AdapterError(403, "admin_required", "admin role required")
        return self._run_gc()

    def close(self) -> None:
        self._stop.set()
        if self._gc_thread is not None:
            self._gc_thread.join(timeout=2)
        with self._handles_lock:
            handles = list(self._handles.items())
            self._handles.clear()
        if self.state.durable or self.audit.journal is not None:
            for _lease_ref, sandbox in handles:
                try:
                    sandbox.close()
                except Exception:
                    pass
        else:
            for lease_ref, sandbox in handles:
                record = self.state.get_lease(lease_ref)
                try:
                    sandbox.kill()
                    if record:
                        self._audit(
                            record,
                            "shutdown_cleanup",
                            uuid.uuid4().hex[:16],
                            "ok",
                            time.perf_counter(),
                        )
                        self.state.delete_lease(record)
                except Exception as error:
                    if record:
                        self._audit(
                            record,
                            "shutdown_cleanup",
                            uuid.uuid4().hex[:16],
                            "error",
                            time.perf_counter(),
                            error_type=type(error).__name__,
                        )
        self.audit.close()
        self.state.close()

    # Internal helpers -----------------------------------------------

    def _workspace(
        self, profile: ProfileConfig, auth: AuthContext, session_hash: str
    ) -> Tuple[Any, Optional[str], bool, Dict[str, Any]]:
        workspace = profile.workspace
        if workspace.mode == "ephemeral":
            return None, None, False, {}
        if workspace.mode == "existing-volume":
            assert workspace.volume_id is not None
            volume = self._volume_connector(
                workspace.volume_id, **self.backends.get(profile.backend_id).kwargs()
            )
            mounted: Any = VolumeMount(volume, read_only=True) if workspace.read_only else volume
            return volume, workspace.volume_id, False, {workspace.mount_path: mounted}
        name = workspace.volume_name or (
            "cwa-" + _digest(auth.tenant_id, 12) + "-" + session_hash[:20]
        )
        volume = self._volume_factory(
            name, driver=workspace.driver, **self.backends.get(profile.backend_id).kwargs()
        )
        volume_id = str(getattr(volume, "volume_id", name))
        mounted = VolumeMount(volume, read_only=True) if workspace.read_only else volume
        return volume, volume_id, True, {workspace.mount_path: mounted}

    def _task_plan(self, plan_ref: str, auth: AuthContext) -> TaskPlanRecord:
        if not isinstance(plan_ref, str) or not TASK_PLAN_REF_RE.fullmatch(plan_ref):
            raise AdapterError(404, "task_plan_not_found", "task plan was not found")
        plan = self.state.get_task_plan(plan_ref)
        if plan is None or (plan.tenant_id != auth.tenant_id and not auth.is_admin):
            raise AdapterError(404, "task_plan_not_found", "task plan was not found")
        return plan

    def _task(self, task_ref: str, auth: AuthContext) -> TaskRecord:
        if not isinstance(task_ref, str) or not TASK_REF_RE.fullmatch(task_ref):
            raise AdapterError(404, "task_not_found", "task was not found")
        task = self.state.get_task(task_ref)
        if task is None or (task.tenant_id != auth.tenant_id and not auth.is_admin):
            raise AdapterError(404, "task_not_found", "task was not found")
        if self._identity_hash(auth) != task.requester_hash and not auth.is_admin:
            raise AdapterError(404, "task_not_found", "task was not found")
        return task

    def _task_template_for_plan(
        self, plan: TaskPlanRecord, auth: AuthContext
    ) -> TaskTemplateConfig:
        template = self.task_templates.get(plan.template_name)
        if (
            template is None
            or not auth.permits_task_template(template.name)
            or not auth.permits_profile(template.profile)
        ):
            raise AdapterError(403, "task_template_denied", "task template is not available")
        if template.digest != plan.template_digest:
            raise AdapterError(
                409,
                "task_template_changed",
                "task template changed after the plan was created; create a new plan",
            )
        # Legacy plans must be re-created: they did not bind execution policy.
        if plan.runtime_policy_sha256 != self._runtime_policy_digest(template.profile):
            raise AdapterError(
                409, "runtime_policy_changed", "execution policy changed; create a new plan"
            )
        return template

    def _runtime_policy_digest(self, profile_name: str) -> str:
        profile = self.profiles[profile_name]
        preset = self.template_presets.get(profile.template_preset or "")
        policy = self.mcp_policies.get(profile.mcp_policy or "")
        # References, not resolved Secret values. Credential rotation does not
        # invalidate approval; endpoint, image and execution-policy changes do.
        return self._json_digest(
            {
                "profile": asdict(profile),
                "backend": self.backends.get(profile.backend_id).fingerprint,
                "preset": asdict(preset) if preset else None,
                "mcp": asdict(policy) if policy else None,
            }
        )

    def _expire_plan(self, plan: TaskPlanRecord) -> None:
        if (
            plan.state in {"pending_approval", "approved", "ready"}
            and time.time() >= plan.expires_at
        ):
            plan.state = "expired"
            self.state.put_task_plan(plan)
            raise AdapterError(409, "plan_expired", "task plan has expired")

    def _identity_hash(self, auth: AuthContext) -> str:
        return hmac.new(
            self.config.session_hmac_key.encode("utf-8"),
            f"{auth.tenant_id}\0{auth.subject}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    @staticmethod
    def _json_digest(value: Any) -> str:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        return hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _task_plan_result(plan: TaskPlanRecord) -> Dict[str, Any]:
        return {
            "plan_ref": plan.plan_ref,
            "task_template": plan.template_name,
            "backend_id": plan.backend_id,
            "runtime_policy_sha256": plan.runtime_policy_sha256,
            "template_sha256": plan.template_digest,
            "parameters_sha256": plan.parameters_sha256,
            "command_sha256": plan.command_sha256,
            "state": plan.state,
            "approval_required": plan.approval_required,
            "created_at": _timestamp(plan.created_at),
            "expires_at": _timestamp(plan.expires_at),
            "approved_at": _timestamp(plan.approved_at) if plan.approved_at else None,
            "task_ref": plan.submitted_task_ref,
        }

    @staticmethod
    def _task_result_value(task: TaskRecord) -> Dict[str, Any]:
        value: Dict[str, Any] = {
            "task_ref": task.task_ref,
            "plan_ref": task.plan_ref,
            "task_template": task.template_name,
            "profile": task.profile,
            "backend_id": task.backend_id,
            "state": task.state,
            "created_at": _timestamp(task.created_at),
            "updated_at": _timestamp(task.updated_at),
            "result_ready": task.result is not None,
            "receipt_ready": task.receipt is not None,
            "execution_state": task.result.get("execution_state", task.state)
            if task.result is not None
            else task.state,
            "sandbox_cleanup_status": task.cleanup_status,
            # API release cannot establish physical object-store reclamation.
            "snapshot_storage_cleanup_status": "not_verified",
        }
        if task.result is not None:
            value["result"] = task.result
        if task.receipt is not None:
            value["receipt"] = task.receipt
        return value

    def _read_task_output(
        self,
        sandbox: Any,
        template: TaskTemplateConfig,
        output: TaskOutputConfig,
    ) -> Tuple[Optional[Any], Dict[str, Any], Optional[str]]:
        try:
            entry = sandbox.files.stat(output.path)
            declared_size = _entry_size(entry)
        except Exception:
            declared_size = None
        if declared_size is not None and declared_size > output.max_bytes:
            return (
                None,
                {
                    "name": output.name,
                    "path_sha256": hashlib.sha256(output.path.encode("utf-8")).hexdigest(),
                    "present": True,
                    "required": output.required,
                    "bytes": declared_size,
                    "exposed": False,
                },
                f"output {output.name!r} exceeds its size limit",
            )
        try:
            raw = sandbox.files.read(output.path)
        except Exception:
            evidence = {
                "name": output.name,
                "path_sha256": hashlib.sha256(output.path.encode("utf-8")).hexdigest(),
                "present": False,
                "required": output.required,
            }
            error = f"required output {output.name!r} is missing" if output.required else None
            return None, evidence, error
        if isinstance(raw, bytes):
            raw_bytes = raw
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                return None, {"name": output.name, "present": True}, "output is not UTF-8"
        else:
            text = str(raw)
            raw_bytes = text.encode("utf-8")
        evidence = {
            "name": output.name,
            "path_sha256": hashlib.sha256(output.path.encode("utf-8")).hexdigest(),
            "present": True,
            "required": output.required,
            "bytes": len(raw_bytes),
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "exposed": output.expose == "content",
        }
        if len(raw_bytes) > output.max_bytes:
            return None, evidence, f"output {output.name!r} exceeds its size limit"
        try:
            value: Any = json.loads(text) if output.format == "json" else text
            template.validate_output(output, value)
        except (json.JSONDecodeError, ValueError) as error:
            return None, evidence, str(error)
        return (value if output.expose == "content" else None), evidence, None

    def _finalize_task(self, task_ref: str, auth: AuthContext) -> Dict[str, Any]:
        request_id = uuid.uuid4().hex[:16]
        with self.state.lock(f"task:{task_ref}", self.config.lock_ttl_seconds):
            task = self._task(task_ref, auth)
            if task.receipt is not None:
                return self._task_result_value(task)
            plan = self._task_plan(task.plan_ref, auth)
            template = self.task_templates.get(task.template_name)
            if template is None or template.digest != task.template_digest:
                raise AdapterError(
                    409, "task_template_changed", "cannot finalize with a changed task template"
                )
            output_values: Dict[str, Any]
            output_evidence: list[Dict[str, Any]]
            if task.state == "cleanup_pending" and task.result is not None:
                job_state = str(task.result["execution_state"])
                exit_code = task.result.get("exit_code")
                sandbox_ref = task.result.get("sandbox_ref")
                output_values = dict(task.result.get("outputs", {}))
                output_evidence = list(task.result.get("output_evidence", []))
                validation_errors = (
                    ["previous output validation failed"]
                    if task.result.get("output_validation") == "failed"
                    else []
                )
            elif task.state == "setup_failed":
                job_state = "setup_failed"
                exit_code = None
                sandbox_ref = None
                output_values = {}
                output_evidence = []
                validation_errors = []
            else:
                if not task.job_ref or not task.lease_ref:
                    raise AdapterError(409, "task_not_ready", "task has not started")
                job, record = self._job(task.job_ref, auth)
                self._refresh_job(job, record)
                if job.state in {"running", "starting"}:
                    raise AdapterError(409, "task_running", "task is still running")
                task.state = job.state
                job_state = job.state
                exit_code = job.exit_code
                sandbox_ref = record.sandbox_ref
                output_values = {}
                output_evidence = []
                validation_errors = []
                if job_state == "succeeded":
                    sandbox = self._sandbox(record)
                    for output in template.outputs:
                        value, evidence, error = self._read_task_output(sandbox, template, output)
                        output_evidence.append(evidence)
                        if value is not None:
                            output_values[output.name] = value
                        if error:
                            validation_errors.append(error)

            cleanup = task.cleanup_status
            if task.lease_ref and cleanup != "verified":
                try:
                    self.release(task.lease_ref, {"action": "kill", "request_id": request_id}, auth)
                    cleanup = "verified"
                except Exception as error:
                    cleanup = "pending"
                    task.last_error = type(error).__name__
            task.cleanup_status = cleanup
            if validation_errors:
                final_state = "output_validation_failed"
            elif job_state == "succeeded":
                final_state = "succeeded"
            else:
                final_state = job_state
            task.updated_at = time.time()
            task.result = {
                "state": final_state,
                "execution_state": job_state,
                "exit_code": exit_code,
                "sandbox_ref": sandbox_ref,
                "outputs": output_values,
                "output_evidence": output_evidence,
                "output_validation": "ok" if not validation_errors else "failed",
                "cleanup": cleanup,
            }
            if cleanup == "pending":
                task.state = "cleanup_pending"
                self.state.put_task(task)
                return self._task_result_value(task)
            task.state = final_state
            receipt_payload = {
                "version": "1",
                "issuer": "cubesandbox-agent-adapter",
                "task_ref": task.task_ref,
                "plan_ref": task.plan_ref,
                "tenant_hash": _digest(task.tenant_id, 32),
                "requester_hash": task.requester_hash,
                "approver_hash": plan.approved_by_hash,
                "task_template": task.template_name,
                "template_sha256": task.template_digest,
                "profile": task.profile,
                "backend_id": task.backend_id,
                "runtime_policy_sha256": plan.runtime_policy_sha256,
                "parameters_sha256": plan.parameters_sha256,
                "command_sha256": plan.command_sha256,
                "sandbox_ref": sandbox_ref,
                "state": final_state,
                "exit_code": exit_code,
                "outputs": output_evidence,
                "cleanup": cleanup,
                "created_at": _timestamp(task.created_at),
                "completed_at": _timestamp(task.updated_at),
            }
            task.receipt = self._sign_receipt(receipt_payload)
            self.state.put_task(task)
        self._audit_task(
            auth,
            "task_finalize",
            request_id,
            "ok" if final_state == "succeeded" else "error",
            template,
            plan_ref=task.plan_ref,
            task_ref=task.task_ref,
            task_state=final_state,
            cleanup=cleanup,
        )
        return self._task_result_value(task)

    def _sign_receipt(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        key = self.config.effective_receipt_hmac_key.encode("utf-8")
        signature = (
            base64.urlsafe_b64encode(hmac.new(key, encoded, hashlib.sha256).digest())
            .decode("ascii")
            .rstrip("=")
        )
        return {
            "payload": payload,
            "signature": {
                "alg": "HS256",
                "kid": "hmac-" + hashlib.sha256(key).hexdigest()[:12],
                "value": signature,
            },
        }

    def _audit_task(
        self,
        auth: AuthContext,
        action: str,
        request_id: str,
        outcome: str,
        template: TaskTemplateConfig,
        **extra: Any,
    ) -> None:
        event = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "tenant_hash": _digest(auth.tenant_id, 16),
            "runtime": "mcp",
            "action": action,
            "profile": template.profile,
            "backend_id": self.profiles[template.profile].backend_id,
            "task_template": template.name,
            "request_id": request_id,
            "outcome": outcome,
            **{key: value for key, value in extra.items() if value is not None},
        }
        self.audit.emit(event)
        self.metrics.observe(action, outcome, 0.0, runtime="mcp", profile=template.profile)

    def _destroy_owned_volume(self, record: LeaseRecord) -> None:
        if not record.volume_owned or not record.volume_id:
            return
        profile = self.profiles.get(record.profile)
        retain = record.volume_retain_on_kill
        if retain is None:
            retain = profile.workspace.retain_on_kill if profile else True
        if retain:
            return
        try:
            self._volume_destroyer(record.volume_id, **self._backend(record).kwargs())
        except VolumeNotFoundError:
            pass

    def _lease(
        self, lease_ref: str, auth: AuthContext, *, allow_released: bool = False
    ) -> LeaseRecord:
        if not isinstance(lease_ref, str) or not LEASE_REF_RE.fullmatch(lease_ref):
            raise AdapterError(404, "lease_not_found", "lease was not found or has expired")
        record = self.state.get_lease(lease_ref)
        if record is None or (record.state == "released" and not allow_released):
            raise AdapterError(404, "lease_not_found", "lease was not found or has expired")
        if record.tenant_id != auth.tenant_id and not auth.is_admin:
            raise AdapterError(404, "lease_not_found", "lease was not found or has expired")
        if not auth.permits_profile(record.profile):
            raise AdapterError(403, "profile_denied", "lease profile is not allowed")
        if (
            self.audit.journal is not None
            and _action.get() not in LEASE_RECOVERY_ACTIONS
            and self.audit.journal.lease_quarantined(record.lease_ref)
        ):
            raise AdapterError(
                409,
                "lease_quarantined",
                "previous execution outcome is unknown; inspect status or release with action=kill; do not retry",
            )
        return record

    def _reuse_or_expire_lease(
        self, existing: LeaseRecord, request_id: str, started: float
    ) -> Optional[Dict[str, Any]]:
        with self._lease_lock(existing):
            record = self.state.get_lease(existing.lease_ref)
            if record is None or record.state == "released":
                return None
            try:
                info = self._sandbox(record).get_info()
            except SandboxNotFoundError:
                if self.state.list_checkpoints(record.lease_ref):
                    raise AdapterError(
                        409,
                        "expired_lease_has_checkpoints",
                        "sandbox expired with checkpoints; operator cleanup is required",
                    ) from None
                self._destroy_owned_volume(record)
                self.state.delete_lease(record)
                with self._handles_lock:
                    stale = self._handles.pop(record.lease_ref, None)
                if stale is not None:
                    try:
                        stale.close()
                    except Exception:
                        pass
                self._audit(record, "lease_expired", request_id, "ok", started)
                return None
            except Exception as error:
                raise AdapterError(
                    409,
                    "sandbox_state_unknown",
                    "existing sandbox status could not be confirmed",
                ) from error
            live_state = str(info.get("state") or "")
            if live_state not in {"running", "paused"}:
                raise AdapterError(
                    409,
                    "sandbox_state_unknown",
                    "existing sandbox is not in a reusable state",
                )
            record.state = live_state
            record.last_used_at = time.time()
            record.version += 1
            self.state.put_lease(record)
            result = self._lease_result(record, reused=True)
            self._audit(record, "acquire", request_id, "ok", started, reused=True)
            return result

    def _sandbox(self, record: LeaseRecord) -> Any:
        if (
            self.audit.journal is not None
            and _action.get() not in LEASE_RECOVERY_ACTIONS | {"acquire", "_run_gc", "force_gc"}
            and self.audit.journal.lease_quarantined(record.lease_ref)
        ):
            raise AdapterError(
                409,
                "lease_quarantined",
                "previous execution outcome is unknown; inspect status or kill the lease",
            )
        backend = self._backend(record)
        with self._handles_lock:
            sandbox = self._handles.get(record.lease_ref)
        if sandbox is not None:
            return sandbox
        sandbox = self._sandbox_connector(record.sandbox_id, **backend.kwargs())
        if record.traffic_access_token and hasattr(sandbox, "_data"):
            sandbox._data["trafficAccessToken"] = record.traffic_access_token
        with self._handles_lock:
            raced = self._handles.setdefault(record.lease_ref, sandbox)
        if raced is not sandbox:
            try:
                sandbox.close()
            except Exception:
                pass
        return raced

    def _backend(self, record: LeaseRecord) -> BackendConfig:
        try:
            backend = self.backends.get(record.backend_id)
        except RuntimeError as error:
            raise AdapterError(
                409, "backend_unavailable", "resource backend is no longer configured"
            ) from error
        if record.backend_fingerprint and record.backend_fingerprint != backend.fingerprint:
            raise AdapterError(
                409,
                "backend_binding_changed",
                "backend endpoints changed; live resources require operator migration",
            )
        return backend

    def _lease_lock(self, record: LeaseRecord, ttl: Optional[int] = None):
        return self.state.lock(f"lease:{record.lease_ref}", ttl or self.config.lock_ttl_seconds)

    def _touch(self, record: LeaseRecord, state: Optional[str] = None) -> None:
        record.last_used_at = time.time()
        if state:
            record.state = state
        record.version += 1
        record.last_error = None
        self.state.put_lease(record)

    def _job(self, job_ref: str, auth: AuthContext) -> Tuple[JobRecord, LeaseRecord]:
        if not isinstance(job_ref, str) or not JOB_REF_RE.fullmatch(job_ref):
            raise AdapterError(404, "job_not_found", "job was not found")
        job = self.state.get_job(job_ref)
        if job is None:
            raise AdapterError(404, "job_not_found", "job was not found")
        record = self._lease(job.lease_ref, auth)
        if job.tenant_id != record.tenant_id:
            raise AdapterError(404, "job_not_found", "job was not found")
        return job, record

    def _refresh_job(self, job: JobRecord, record: LeaseRecord) -> None:
        if job.state not in {"running", "starting"}:
            return
        with self._lease_lock(record):
            self._refresh_job_locked(job, record)

    def _refresh_job_locked(self, job: JobRecord, record: LeaseRecord) -> None:
        if job.state not in {"running", "starting"}:
            return
        try:
            sandbox = self._sandbox(record)
            if sandbox.files.exists(job.exit_path):
                raw = sandbox.files.read(job.exit_path).strip()
                job.exit_code = int(raw)
                job.state = "succeeded" if job.exit_code == 0 else "failed"
            else:
                live = sandbox.commands.run(f"kill -0 {job.pid} 2>/dev/null", timeout=10)
                if live.exit_code == 0:
                    job.last_observation = "confirmed"
                    self.state.put_job(job)
                    return
                job.state = "failed"
            job.last_observation = "confirmed"
            job.updated_at = time.time()
            self.state.put_job(job)
            self._refresh_gauges()
        except SandboxNotFoundError:
            job.state = "orphaned"
            job.last_observation = "expired"
            self.state.put_job(job)
        except AdapterError:
            raise
        except Exception:
            job.last_observation = "unknown"
            self.state.put_job(job)

    def _active_jobs_locked(self, record: LeaseRecord) -> list[JobRecord]:
        jobs = self.state.list_jobs(lease_ref=record.lease_ref)
        for job in jobs:
            if job.command_sha256 == "pty":
                self._refresh_pty_locked(job, record)
            else:
                self._refresh_job_locked(job, record)
        return [job for job in jobs if job.state in {"starting", "running"}]

    def _read_job_file(self, record: LeaseRecord, path: str) -> str:
        if not path:
            return ""
        try:
            content = self._sandbox(record).files.read(path)
        except Exception:
            return ""
        return _truncate(content, MAX_JOB_OUTPUT_BYTES)[0]

    def _job_result(self, job: JobRecord, record: LeaseRecord) -> Dict[str, Any]:
        return {
            "executor": "cubesandbox-microvm",
            "sandbox_ref": record.sandbox_ref,
            "job_ref": job.job_ref,
            "backend_id": record.backend_id,
            "state": "unknown" if job.last_observation == "unknown" else job.state,
            "last_known_state": job.state,
            "observation": job.last_observation,
            "exit_code": job.exit_code,
            "cancelled": job.cancelled,
            "created_at": _timestamp(job.created_at),
            "updated_at": _timestamp(job.updated_at),
        }

    def _pty(self, pty_ref: str, auth: AuthContext) -> Tuple[JobRecord, LeaseRecord]:
        if not isinstance(pty_ref, str) or not PTY_REF_RE.fullmatch(pty_ref):
            raise AdapterError(404, "pty_not_found", "PTY was not found")
        pty = self.state.get_job(pty_ref)
        if pty is None or pty.command_sha256 != "pty":
            raise AdapterError(404, "pty_not_found", "PTY was not found")
        record = self._lease(pty.lease_ref, auth)
        if pty.tenant_id != record.tenant_id:
            raise AdapterError(404, "pty_not_found", "PTY was not found")
        return pty, record

    def _refresh_pty(self, pty: JobRecord, record: LeaseRecord) -> None:
        if pty.state not in {"running", "starting"}:
            return
        with self._lease_lock(record):
            self._refresh_pty_locked(pty, record)

    def _refresh_pty_locked(self, pty: JobRecord, record: LeaseRecord) -> None:
        if pty.state not in {"running", "starting"}:
            return
        try:
            result = self._sandbox(record).commands.run(
                f"kill -0 {pty.pid} 2>/dev/null", timeout=10
            )
        except Exception:
            return
        if result.exit_code != 0:
            pty.state = "exited"
            pty.updated_at = time.time()
            self.state.put_job(pty)
            self._refresh_gauges()

    @staticmethod
    def _pty_dimension(value: Any, name: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 1000:
            raise AdapterError(400, "invalid_pty_size", f"{name} must be an integer from 1 to 1000")
        return value

    @staticmethod
    def _pty_result(pty: JobRecord, record: LeaseRecord) -> Dict[str, Any]:
        return {
            "executor": "cubesandbox-microvm",
            "sandbox_ref": record.sandbox_ref,
            "pty_ref": pty.job_ref,
            "state": pty.state,
            "exit_code": pty.exit_code,
            "created_at": _timestamp(pty.created_at),
            "updated_at": _timestamp(pty.updated_at),
        }

    def _checkpoint(
        self, checkpoint_ref: str, record: LeaseRecord, auth: AuthContext
    ) -> CheckpointRecord:
        del auth
        if not isinstance(checkpoint_ref, str) or not CHECKPOINT_REF_RE.fullmatch(checkpoint_ref):
            raise AdapterError(404, "checkpoint_not_found", "checkpoint was not found")
        checkpoint = self.state.get_checkpoint(checkpoint_ref)
        if checkpoint is None or checkpoint.lease_ref != record.lease_ref:
            raise AdapterError(404, "checkpoint_not_found", "checkpoint was not found")
        return checkpoint

    def _require_checkpoints(self, profile: ProfileConfig, record: LeaseRecord) -> None:
        if not profile.checkpoints_enabled:
            raise AdapterError(403, "checkpoint_denied", "checkpoints are disabled by profile")
        if (record.volume_id or record.attached_volumes) and not profile.allow_checkpoint_with_mounts:
            raise AdapterError(
                409,
                "checkpoint_with_mount_denied",
                "mounted-workspace checkpoints require explicit profile opt-in",
            )

    @staticmethod
    def _resolve_checkpoint_ttl(profile: ProfileConfig, body: Dict[str, Any]) -> Optional[int]:
        raw_ttl = body.get("ttl_seconds")
        if raw_ttl is not None:
            if isinstance(raw_ttl, bool) or not isinstance(raw_ttl, int) or raw_ttl < 1:
                raise AdapterError(
                    400, "invalid_checkpoint_ttl", "ttl_seconds must be a positive integer"
                )
            if (
                profile.max_checkpoint_ttl_seconds is not None
                and raw_ttl > profile.max_checkpoint_ttl_seconds
            ):
                raise AdapterError(
                    403,
                    "checkpoint_ttl_exceeded",
                    "requested checkpoint ttl_seconds exceeds profile maximum",
                )
            return raw_ttl
        if profile.default_checkpoint_ttl_seconds is not None:
            return profile.default_checkpoint_ttl_seconds
        if profile.max_checkpoint_ttl_seconds is not None:
            return profile.max_checkpoint_ttl_seconds
        return None

    @staticmethod
    def _resolve_resource_request(
        profile: ProfileConfig, body: Dict[str, Any], *, apply_defaults: bool
    ) -> Tuple[Optional[int], Optional[int], Optional[str]]:
        raw_cpu = body.get("cpu_count")
        cpu_count: Optional[int] = None
        if raw_cpu is not None:
            if isinstance(raw_cpu, bool) or not isinstance(raw_cpu, int) or raw_cpu < 1000 or raw_cpu % 1000 != 0:
                raise AdapterError(
                    400,
                    "invalid_cpu_count",
                    "cpu_count must be a positive whole-core millicore multiple of 1000",
                )
            if profile.max_cpu_count is None:
                raise AdapterError(
                    403,
                    "resource_override_denied",
                    "cpu_count override is not enabled by profile",
                )
            if raw_cpu > profile.max_cpu_count:
                raise AdapterError(
                    403,
                    "resource_limit_exceeded",
                    "requested cpu_count exceeds profile maximum",
                )
            cpu_count = raw_cpu
        elif apply_defaults:
            cpu_count = profile.default_cpu_count

        raw_mem = body.get("memory_mb")
        memory_mb: Optional[int] = None
        if raw_mem is not None:
            if isinstance(raw_mem, bool) or not isinstance(raw_mem, int) or raw_mem < 128:
                raise AdapterError(
                    400,
                    "invalid_memory_mb",
                    "memory_mb must be an integer of at least 128 MiB",
                )
            if profile.max_memory_mb is None:
                raise AdapterError(
                    403,
                    "resource_override_denied",
                    "memory_mb override is not enabled by profile",
                )
            if raw_mem > profile.max_memory_mb:
                raise AdapterError(
                    403,
                    "resource_limit_exceeded",
                    "requested memory_mb exceeds profile maximum",
                )
            memory_mb = raw_mem
        elif apply_defaults:
            memory_mb = profile.default_memory_mb

        raw_rootfs = body.get("rootfs_size")
        rootfs_size: Optional[str] = None
        if raw_rootfs is not None:
            try:
                normalized_rootfs, mib = parse_rootfs_size_mib("rootfs_size", raw_rootfs)
            except RuntimeError as error:
                raise AdapterError(400, "invalid_rootfs_size", str(error)) from error
            if profile.max_rootfs_size is None:
                raise AdapterError(
                    403,
                    "resource_override_denied",
                    "rootfs_size override is not enabled by profile",
                )
            _, max_mib = parse_rootfs_size_mib("max_rootfs_size", profile.max_rootfs_size)
            if mib > max_mib:
                raise AdapterError(
                    403,
                    "resource_limit_exceeded",
                    "requested rootfs_size exceeds profile maximum",
                )
            rootfs_size = normalized_rootfs
        elif apply_defaults:
            rootfs_size = profile.default_rootfs_size

        return cpu_count, memory_mb, rootfs_size

    @staticmethod
    def _extract_runtime_spec(info: Any) -> Optional[Dict[str, Any]]:
        if info is None:
            return None
        spec: Dict[str, Any] = {}
        pairs = (
            ("cpu_count", "cpuCount"),
            ("cpu_milli", "cpuMilli"),
            ("memory_mb", "memoryMB"),
            ("disk_size_mb", "diskSizeMB"),
            ("backend", "backend"),
            ("envd_version", "envdVersion"),
        )
        for attr_name, dict_key in pairs:
            val = getattr(info, attr_name, None)
            if val is None and isinstance(info, dict):
                val = info.get(dict_key)
            if val not in (None, ""):
                spec[attr_name] = val
        return spec or None

    @staticmethod
    def _lease_resources(record: LeaseRecord) -> Optional[Dict[str, Any]]:
        resources: Dict[str, Any] = {}
        if record.cpu_count is not None:
            resources["cpu_count"] = record.cpu_count
        if record.memory_mb is not None:
            resources["memory_mb"] = record.memory_mb
        if record.rootfs_size is not None:
            resources["rootfs_size"] = record.rootfs_size
        return resources or None

    @staticmethod
    def _checkpoint_result(
        checkpoint: CheckpointRecord,
        record: LeaseRecord,
        request_id: Optional[str],
    ) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "executor": "cubesandbox-microvm",
            "sandbox_ref": record.sandbox_ref,
            "checkpoint_ref": checkpoint.checkpoint_ref,
            "name": checkpoint.name,
            "mode": checkpoint.mode,
            "created_at": _timestamp(checkpoint.created_at),
        }
        if checkpoint.ttl_seconds is not None:
            result["ttl_seconds"] = checkpoint.ttl_seconds
        if checkpoint.expires_at is not None:
            result["expires_at"] = checkpoint.expires_at
        if request_id is not None:
            result["request_id"] = request_id
        return result

    @staticmethod
    def _lease_result(record: LeaseRecord, reused: bool) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "executor": "cubesandbox-microvm",
            "lease_ref": record.lease_ref,
            "backend_id": record.backend_id,
            "template_version": record.template_version,
            "sandbox_ref": record.sandbox_ref,
            "profile": record.profile,
            "reused": reused,
            "state": record.state,
            "persistent_workspace": bool(record.volume_id or record.attached_volumes),
        }
        resources = CubeAdapter._lease_resources(record)
        if resources:
            result["resources"] = resources
        if record.attached_volumes:
            result["attached_volumes"] = list(record.attached_volumes)
        return result

    def _audit(
        self,
        record: LeaseRecord,
        action: str,
        request_id: str,
        outcome: str,
        started: float,
        **extra: Any,
    ) -> None:
        elapsed = max(0.0, time.perf_counter() - started)
        event = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "tenant_hash": _digest(record.tenant_id, 16),
            "runtime": record.runtime,
            "session_hash": record.session_hash,
            "action": action,
            "profile": record.profile,
            "lease_ref": record.lease_ref,
            "backend_id": record.backend_id,
            "sandbox_ref": record.sandbox_ref,
            "request_id": request_id,
            "outcome": outcome,
            "duration_ms": round(elapsed * 1000),
            **extra,
        }
        self.audit.emit(event)
        self.metrics.observe(
            action,
            outcome,
            elapsed,
            runtime=record.runtime,
            profile=record.profile,
        )

    def _refresh_gauges(self) -> None:
        leases = self.state.list_leases()
        jobs = self.state.list_jobs()
        self.metrics.active_leases.set(len([item for item in leases if item.state != "released"]))
        self.metrics.active_jobs.set(
            len([item for item in jobs if item.state in {"starting", "running"}])
        )

    def _gc_loop(self) -> None:
        last_gc = 0.0
        while not self._stop.wait(
            min(self.config.gc_interval_seconds, self.config.keepalive_interval_seconds)
        ):
            try:
                for record in self.state.list_leases():
                    profile = self.profiles.get(record.profile)
                    if not profile or not profile.keepalive_enabled or record.state != "running":
                        continue
                    if (
                        time.time() - record.last_renewed_at
                        < self.config.keepalive_interval_seconds
                    ):
                        continue
                    if time.time() >= record.created_at + profile.max_keepalive_seconds:
                        continue
                    if any(
                        job.state in {"running", "starting"}
                        for job in self.state.list_jobs(lease_ref=record.lease_ref)
                    ):
                        self.lease_renew(
                            record.lease_ref,
                            {},
                            AuthContext(
                                record.tenant_id, "lease-maintainer", roles=frozenset({"admin"})
                            ),
                        )
                if time.monotonic() - last_gc >= self.config.gc_interval_seconds:
                    self._run_gc()
                    last_gc = time.monotonic()
            except Exception:
                continue

    def _run_gc(self) -> Dict[str, Any]:
        now = time.time()
        collected = 0
        failed = 0
        for record in self.state.list_leases():
            profile = self.profiles.get(record.profile)
            if profile is None or record.state == "released":
                continue
            if now - record.last_used_at < profile.lease_idle_ttl_seconds:
                continue
            started = time.perf_counter()
            try:
                with self._lease_lock(record):
                    latest = self.state.get_lease(record.lease_ref)
                    if latest is None or now - latest.last_used_at < profile.lease_idle_ttl_seconds:
                        continue
                    if self.audit.journal is not None:
                        self._audit(
                            latest, "gc_release_intent", uuid.uuid4().hex[:16], "pending", started
                        )
                    try:
                        self._sandbox(latest).kill()
                    except SandboxNotFoundError:
                        pass
                    latest.state = "released"
                    self._destroy_owned_volume(latest)
                    self.state.delete_lease(latest)
                    with self._handles_lock:
                        self._handles.pop(latest.lease_ref, None)
                    self._audit(
                        latest,
                        "gc_release",
                        uuid.uuid4().hex[:16],
                        "ok",
                        started,
                    )
                    collected += 1
                    self.metrics.gc_actions.labels("ok").inc()
            except Exception as error:
                record.last_error = type(error).__name__
                self.state.put_lease(record)
                failed += 1
                self.metrics.gc_actions.labels("error").inc()
                if not isinstance(error, AdapterError) or error.status >= 500:
                    # The kill / volume deletion may have happened. Keep the
                    # GC intent unresolved rather than reporting known cleanup.
                    raise
        self._refresh_gauges()
        return {"collected": collected, "failed": failed}


def _timestamp(value: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(value))


def _redact_entry(value: Any) -> Dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    allowed = {
        "name",
        "path",
        "type",
        "size",
        "mode",
        "permissions",
        "modified_time",
        "modifiedTime",
        "is_dir",
        "isDir",
    }
    return {key: item for key, item in value.items() if key in allowed}


def _redact_entries(values: Any) -> list[Dict[str, Any]]:
    if not isinstance(values, list):
        return []
    return [_redact_entry(item) for item in values[:1000]]


def _entry_size(value: Any) -> Optional[int]:
    if not isinstance(value, dict):
        return None
    for key in ("size", "sizeBytes", "size_bytes"):
        if key in value:
            try:
                return int(value[key])
            except (TypeError, ValueError):
                return None
    return None
