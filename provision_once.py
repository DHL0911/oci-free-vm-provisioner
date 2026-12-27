"""Always Free OCI A1.Flex VM provisioner loop for GitHub Actions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import random
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import oci


TARGET_NAME = "pingme-arm"
SHAPE = "VM.Standard.A1.Flex"
WORKFLOW_FILE = "oci-provision.yml"
KST = timezone(timedelta(hours=9))
MAX_FREE_OCPUS = 2.0
MAX_FREE_MEMORY_GB = 12.0
CANDIDATES = (
    {"ocpus": 2.0, "memory_in_gbs": 12.0},
    {"ocpus": 1.0, "memory_in_gbs": 6.0},
)
BASE_INTERVAL_SECONDS = 90.0
JITTER_MAX_SECONDS = 10.0
RATE_LIMIT_BASE_SECONDS = 180.0
RATE_LIMIT_MAX_SECONDS = 600.0
RUNNING_WAIT_TIMEOUT_SECONDS = 180.0
RUNNING_POLL_INTERVAL_SECONDS = 5.0
_WEBHOOK_RE = re.compile(
    r"https://hooks\.slack\.com/services/[A-Za-z0-9]+/[A-Za-z0-9]+/[A-Za-z0-9]+"
)


def log(event: dict) -> None:
    now = datetime.now(KST).isoformat(timespec="seconds")
    print(json.dumps({"ts_kst": now, **event}, ensure_ascii=False), flush=True)


def write_private_file(path: Path, content: str) -> None:
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)


def eligible_candidates(remaining_ocpus: float, remaining_memory_gb: float) -> list[dict]:
    spec = (os.environ.get("TARGET_SPEC") or "auto").strip().lower()
    if spec == "2c12g":
        pool = [CANDIDATES[0]]
    elif spec == "1c6g":
        pool = [CANDIDATES[1]]
    else:
        pool = list(CANDIDATES)
    return [
        cfg
        for cfg in pool
        if cfg["ocpus"] <= remaining_ocpus + 1e-6 and cfg["memory_in_gbs"] <= remaining_memory_gb + 1e-6
    ]


def notify_slack(header: str, summary: str, body_lines: list[str], footer: str) -> str:
    webhook = (os.environ.get("SLACK_WEBHOOK_URL") or "").strip()
    if not _WEBHOOK_RE.fullmatch(webhook):
        return "webhook_missing_or_invalid"
    now_kst = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    payload = {
        "text": f"{header} | {summary}",
        "mrkdwn": False,
        "parse": "none",
        "unfurl_links": False,
        "unfurl_media": False,
        "blocks": [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": header, "emoji": True},
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "\n".join(body_lines),
                    "verbatim": True,
                },
            },
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": f"🕒 {now_kst}  ·  {footer}"}],
            },
        ],
    }
    req = Request(
        webhook,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=10) as resp:
            if resp.status == 200 and resp.read(16).strip() == b"ok":
                return "accepted"
        return "unexpected_response"
    except Exception:
        return "send_failed"


def disable_self_workflow() -> str:
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return "skipped_no_github_env"
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{WORKFLOW_FILE}/disable"
    req = Request(
        url,
        data=b"",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="PUT",
    )
    try:
        with urlopen(req, timeout=10) as resp:
            return "disabled" if resp.status in (200, 204) else f"http_{resp.status}"
    except HTTPError as err:
        return f"http_{err.code}"
    except URLError:
        return "network_error"


def active_compartment_ids(identity_cli, tenancy_id: str) -> list[str]:
    compartments = [tenancy_id]
    try:
        sub = identity_cli.list_compartments(
            tenancy_id, compartment_id_in_subtree=True, lifecycle_state="ACTIVE"
        ).data
        compartments.extend(item.id for item in sub if item.id and item.id != tenancy_id)
    except Exception:
        pass
    return compartments


def inspect_a1_state(compute_cli, compartment_ids: list[str]) -> tuple[object | None, float, float]:
    target = None
    used_ocpus = 0.0
    used_mem = 0.0
    for cid in compartment_ids:
        for inst in compute_cli.list_instances(cid).data:
            if inst.lifecycle_state in ("TERMINATED", "TERMINATING"):
                continue
            if inst.display_name == TARGET_NAME and target is None:
                target = inst
            if inst.shape == SHAPE:
                shape_cfg = getattr(inst, "shape_config", None)
                used_ocpus += float(getattr(shape_cfg, "ocpus", 0.0) or 0.0)
                used_mem += float(getattr(shape_cfg, "memory_in_gbs", 0.0) or 0.0)
    return target, used_ocpus, used_mem


def wait_until_running(compute_cli, instance_id: str, initial_state: str) -> str:
    state = initial_state
    wait_deadline = time.monotonic() + RUNNING_WAIT_TIMEOUT_SECONDS
    while state not in ("RUNNING", "TERMINATED", "TERMINATING") and time.monotonic() < wait_deadline:
        time.sleep(RUNNING_POLL_INTERVAL_SECONDS)
        try:
            state = compute_cli.get_instance(instance_id).data.lifecycle_state
        except oci.exceptions.ServiceError as err:
            if err.status == 404:
                return "TERMINATED"
            log({"phase": "wait_running", "http_status": err.status, "code": err.code})
    return state


def main() -> int:
    cfg_path = Path("/tmp/oci_config")
    key_path = Path("/tmp/oci_api_key.pem")
    max_run_seconds = max(10, int(os.environ.get("MAX_RUN_SECONDS") or "810"))
    deadline = time.monotonic() + max_run_seconds

    try:
        write_private_file(cfg_path, os.environ["OCI_CONFIG"])
        write_private_file(key_path, os.environ["OCI_API_KEY_PEM"])
        ssh_pub = os.environ["OCI_SSH_PUBLIC_KEY"].strip()
        ad = os.environ["OCI_AD"].strip()
        subnet_id = os.environ["OCI_SUBNET_ID"].strip()
        image_id = os.environ["OCI_IMAGE_ID"].strip()

        cfg = oci.config.from_file(file_location=str(cfg_path))
        tenancy_id = cfg["tenancy"]
        region = cfg.get("region", "unknown")
        identity_cli = oci.identity.IdentityClient(
            cfg, retry_strategy=oci.retry.NoneRetryStrategy()
        )
        compute_cli = oci.core.ComputeClient(
            cfg, retry_strategy=oci.retry.NoneRetryStrategy()
        )
        compartment_ids = active_compartment_ids(identity_cli, tenancy_id)
        run_number = int(os.environ.get("GITHUB_RUN_NUMBER") or "1")

        attempt = 0
        consecutive_429 = 0
        while True:
            try:
                target, used_ocpus, used_mem = inspect_a1_state(compute_cli, compartment_ids)
            except oci.exceptions.ServiceError as err:
                log({"phase": "list_instances", "attempt": attempt + 1, "http_status": err.status, "code": err.code})
                if err.status in (401, 403):
                    return 1
                if err.status == 429 or err.code == "TooManyRequests":
                    consecutive_429 += 1
                    sleep_seconds = min(RATE_LIMIT_MAX_SECONDS, RATE_LIMIT_BASE_SECONDS * (2 ** (consecutive_429 - 1)))
                    # Honor cooldown even past deadline so concurrency holds the next scheduled run.
                    time.sleep(sleep_seconds)
                    if time.monotonic() >= deadline:
                        return 0
                    continue
                sleep_seconds = BASE_INTERVAL_SECONDS + random.uniform(0, JITTER_MAX_SECONDS)
                if time.monotonic() + sleep_seconds >= deadline:
                    return 0
                time.sleep(sleep_seconds)
                continue

            if target is not None:
                slack_status = notify_slack(
                    "ℹ️ OCI 목표 VM 이미 존재",
                    f"{target.display_name} ({target.shape}, {target.lifecycle_state})",
                    [
                        f"• *이름*: `{target.display_name}`",
                        f"• *스펙*: `{target.shape}`",
                        f"• *상태*: `{target.lifecycle_state}`",
                        f"• *리전*: `{region}`",
                        "",
                        "기존 목표 인스턴스가 확인되어 자동 재시도를 중단했습니다.",
                    ],
                    "워크플로우 자동 비활성화됨",
                )
                disable_status = disable_self_workflow()
                log({
                    "status": "already_exists",
                    "name": target.display_name,
                    "shape": target.shape,
                    "lifecycle_state": target.lifecycle_state,
                    "slack_notify": slack_status,
                    "workflow_disable": disable_status,
                })
                return 0

            remaining_ocpus = max(0.0, MAX_FREE_OCPUS - used_ocpus)
            remaining_mem = max(0.0, MAX_FREE_MEMORY_GB - used_mem)
            candidates = eligible_candidates(remaining_ocpus, remaining_mem)
            if not candidates:
                slack_status = notify_slack(
                    "⚠️ OCI A1 무료 한도 부족으로 중단",
                    f"잔여 {remaining_ocpus:g} OCPU / {remaining_mem:g}GB",
                    [
                        f"• *현재 A1 사용량*: {used_ocpus:g} OCPU / {used_mem:g}GB",
                        f"• *Always Free 한도*: {MAX_FREE_OCPUS:g} OCPU / {MAX_FREE_MEMORY_GB:g}GB",
                        f"• *리전*: `{region}`",
                        "",
                        "무료 한도 초과 과금을 막기 위해 자동 생성을 중단했습니다.",
                    ],
                    "워크플로우 자동 비활성화됨",
                )
                disable_status = disable_self_workflow()
                log({
                    "status": "free_tier_limit_reached",
                    "used_ocpus": used_ocpus,
                    "used_memory_gb": used_mem,
                    "remaining_ocpus": remaining_ocpus,
                    "remaining_memory_gb": remaining_mem,
                    "slack_notify": slack_status,
                    "workflow_disable": disable_status,
                })
                return 0

            shape_cfg = candidates[(run_number + attempt) % len(candidates)]
            attempt += 1
            try:
                response = compute_cli.launch_instance(
                    oci.core.models.LaunchInstanceDetails(
                        availability_domain=ad,
                        compartment_id=tenancy_id,
                        display_name=TARGET_NAME,
                        shape=SHAPE,
                        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(**shape_cfg),
                        source_details=oci.core.models.InstanceSourceViaImageDetails(
                            source_type="image",
                            image_id=image_id,
                            boot_volume_size_in_gbs=50,
                        ),
                        create_vnic_details=oci.core.models.CreateVnicDetails(
                            subnet_id=subnet_id,
                            assign_public_ip=True,
                        ),
                        metadata={"ssh_authorized_keys": ssh_pub},
                    )
                )
            except oci.exceptions.ServiceError as err:
                msg = (err.message or "").strip()
                rate_limited = err.status == 429 or err.code == "TooManyRequests"
                if rate_limited:
                    consecutive_429 += 1
                    sleep_seconds = min(RATE_LIMIT_MAX_SECONDS, RATE_LIMIT_BASE_SECONDS * (2 ** (consecutive_429 - 1)))
                else:
                    consecutive_429 = 0
                    sleep_seconds = BASE_INTERVAL_SECONDS + random.uniform(0, JITTER_MAX_SECONDS)
                log({
                    "status": "retry_later",
                    "attempt": attempt,
                    "shape": SHAPE,
                    "shape_config": shape_cfg,
                    "remaining_free": {"ocpus": remaining_ocpus, "memory_in_gbs": remaining_mem},
                    "http_status": err.status,
                    "code": err.code,
                    "capacity_full": "Out of host capacity" in msg or "Out of capacity" in msg,
                    "next_sleep_seconds": round(sleep_seconds, 1),
                })
                if err.status in (401, 403):
                    return 1
                if rate_limited:
                    # Honor 429 backoff even past deadline so concurrency blocks immediate next run.
                    time.sleep(sleep_seconds)
                    if time.monotonic() >= deadline:
                        return 0
                    continue
                if time.monotonic() + sleep_seconds >= deadline:
                    return 0
                time.sleep(sleep_seconds)
                continue

            inst = response.data
            final_state = wait_until_running(compute_cli, inst.id, inst.lifecycle_state)
            if final_state in ("TERMINATED", "TERMINATING"):
                log({
                    "status": "launch_failed_after_accept",
                    "attempt": attempt,
                    "shape": SHAPE,
                    "shape_config": shape_cfg,
                    "lifecycle_state": final_state,
                })
                sleep_seconds = BASE_INTERVAL_SECONDS + random.uniform(0, JITTER_MAX_SECONDS)
                if time.monotonic() + sleep_seconds >= deadline:
                    return 0
                time.sleep(sleep_seconds)
                continue

            spec_text = f"{int(shape_cfg['ocpus'])} OCPU / {int(shape_cfg['memory_in_gbs'])}GB"
            if final_state == "RUNNING":
                header = "🎉 OCI 무료 VM 생성 완료 (RUNNING)"
                footer = "RUNNING 확인 완료 · 워크플로우 자동 비활성화됨"
            else:
                header = "⏳ OCI 무료 VM 생성 중 (상태 확인 필요)"
                footer = f"현재 상태 {final_state} · 중복 생성 방지를 위해 워크플로우 비활성화됨"
            slack_status = notify_slack(
                header,
                f"{SHAPE} ({spec_text})",
                [
                    f"• *이름*: `{TARGET_NAME}`",
                    f"• *스펙*: `{SHAPE}` ({spec_text}, 50GB)",
                    f"• *상태*: `{final_state}`",
                    f"• *리전*: `{region}`",
                    "",
                    "OCI 콘솔 또는 로컬 스크립트에서 공인 IP를 확인한 뒤 SSH 접속하세요.",
                ],
                footer,
            )
            disable_status = disable_self_workflow()
            log({
                "status": "created" if final_state == "RUNNING" else "created_pending",
                "attempt": attempt,
                "name": inst.display_name,
                "shape": inst.shape,
                "shape_config": shape_cfg,
                "lifecycle_state": final_state,
                "slack_notify": slack_status,
                "workflow_disable": disable_status,
            })
            return 0
    finally:
        for path in (cfg_path, key_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
