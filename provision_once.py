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
CANDIDATES = (
    {"ocpus": 2.0, "memory_in_gbs": 12.0},
    {"ocpus": 1.0, "memory_in_gbs": 6.0},
)
BASE_INTERVAL_SECONDS = 90.0
JITTER_MAX_SECONDS = 10.0
RATE_LIMIT_BASE_SECONDS = 180.0
RATE_LIMIT_MAX_SECONDS = 900.0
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


def candidate_for(attempt_index: int) -> dict:
    spec = (os.environ.get("TARGET_SPEC") or "auto").strip().lower()
    if spec == "2c12g":
        return CANDIDATES[0]
    if spec == "1c6g":
        return CANDIDATES[1]
    run_number = int(os.environ.get("GITHUB_RUN_NUMBER") or "1")
    return CANDIDATES[(run_number + attempt_index) % len(CANDIDATES)]


def notify_slack(region: str, shape_cfg: dict) -> str:
    webhook = (os.environ.get("SLACK_WEBHOOK_URL") or "").strip()
    if not _WEBHOOK_RE.fullmatch(webhook):
        return "webhook_missing_or_invalid"
    spec_text = f"{int(shape_cfg['ocpus'])} OCPU / {int(shape_cfg['memory_in_gbs'])}GB"
    now_kst = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    payload = {
        "text": f"🎉 OCI 무료 VM 생성 완료 | {SHAPE} ({spec_text})",
        "mrkdwn": False,
        "parse": "none",
        "unfurl_links": False,
        "unfurl_media": False,
        "blocks": [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": "🎉 OCI 무료 VM 생성 완료", "emoji": True},
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"• *이름*: `{TARGET_NAME}`\n"
                        f"• *스펙*: `{SHAPE}` ({spec_text}, 50GB)\n"
                        f"• *리전*: `{region}`\n\n"
                        "OCI 콘솔 또는 로컬 스크립트에서 공인 IP를 확인한 뒤 SSH 접속하세요."
                    ),
                    "verbatim": True,
                },
            },
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": f"🕒 {now_kst}  ·  워크플로우 자동 비활성화됨"}],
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


def main() -> int:
    cfg_path = Path("/tmp/oci_config")
    key_path = Path("/tmp/oci_api_key.pem")
    max_run_seconds = max(10, int(os.environ.get("MAX_RUN_SECONDS") or "720"))
    deadline = time.monotonic() + max_run_seconds

    try:
        write_private_file(cfg_path, os.environ["OCI_CONFIG"])
        write_private_file(key_path, os.environ["OCI_API_KEY_PEM"])
        ssh_pub = os.environ["OCI_SSH_PUBLIC_KEY"].strip()
        ad = os.environ["OCI_AD"].strip()
        subnet_id = os.environ["OCI_SUBNET_ID"].strip()
        image_id = os.environ["OCI_IMAGE_ID"].strip()

        cfg = oci.config.from_file(file_location=str(cfg_path))
        compartment_id = cfg["tenancy"]
        region = cfg.get("region", "unknown")
        compute_cli = oci.core.ComputeClient(
            cfg, retry_strategy=oci.retry.NoneRetryStrategy()
        )

        attempt = 0
        consecutive_429 = 0
        while True:
            try:
                existing = [
                    inst
                    for inst in compute_cli.list_instances(compartment_id).data
                    if inst.lifecycle_state not in ("TERMINATED", "TERMINATING")
                    and (inst.display_name == TARGET_NAME or inst.shape == SHAPE)
                ]
            except oci.exceptions.ServiceError as err:
                log({"phase": "list_instances", "attempt": attempt + 1, "http_status": err.status, "code": err.code})
                if err.status in (401, 403):
                    return 1
                if err.status == 429 or err.code == "TooManyRequests":
                    consecutive_429 += 1
                    sleep_seconds = min(RATE_LIMIT_MAX_SECONDS, RATE_LIMIT_BASE_SECONDS * (2 ** (consecutive_429 - 1)))
                else:
                    sleep_seconds = BASE_INTERVAL_SECONDS + random.uniform(0, JITTER_MAX_SECONDS)
                if time.monotonic() + sleep_seconds >= deadline:
                    return 0
                time.sleep(sleep_seconds)
                continue

            if existing:
                inst = existing[0]
                disable_status = disable_self_workflow()
                log({
                    "status": "already_exists",
                    "name": inst.display_name,
                    "shape": inst.shape,
                    "lifecycle_state": inst.lifecycle_state,
                    "workflow_disable": disable_status,
                })
                return 0

            shape_cfg = candidate_for(attempt)
            attempt += 1
            try:
                response = compute_cli.launch_instance(
                    oci.core.models.LaunchInstanceDetails(
                        availability_domain=ad,
                        compartment_id=compartment_id,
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
                    "http_status": err.status,
                    "code": err.code,
                    "capacity_full": "Out of host capacity" in msg or "Out of capacity" in msg,
                    "next_sleep_seconds": round(sleep_seconds, 1),
                })
                if err.status in (401, 403):
                    return 1
                if time.monotonic() + sleep_seconds >= deadline:
                    return 0
                time.sleep(sleep_seconds)
                continue

            inst = response.data
            slack_status = notify_slack(region, shape_cfg)
            disable_status = disable_self_workflow()
            log({
                "status": "created",
                "attempt": attempt,
                "name": inst.display_name,
                "shape": inst.shape,
                "shape_config": shape_cfg,
                "lifecycle_state": inst.lifecycle_state,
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
