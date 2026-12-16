#!/usr/bin/env python3
"""
Production Atomic VDS Deployment Tool with SHA-256 Hash Verification,
Isolated Staging, Preflight Checks, Post-Deployment Health Probing, and Automatic Rollback.

Usage:
  python deploy_vds.py check     # Computes manifest and local checks
  python deploy_vds.py stage     # Uploads to staging and runs preflight
  python deploy_vds.py deploy    # Stages, runs preflight, deploys, checks, with auto-rollback on failure
  python deploy_vds.py rollback  # Explicitly rolls back to previous release
"""

import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
import time
import uuid
from pathlib import Path, PurePosixPath

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

VDS_HOST = os.getenv("VDS_HOST", "vds")
LOCAL_DIR = Path(__file__).resolve().parent.parent / "vds_bot"
REMOTE_BASE = "/opt/pc-control-bot"
REMOTE_CURRENT = f"{REMOTE_BASE}/current"
SYSTEMD_UNIT_DIR = "/etc/systemd/system"
SERVICE_NAME = "pc-control-bot.service"

MANIFEST_FILES = [
    "vds_bot/__init__.py",
    "vds_bot/action_helpers.py",
    "vds_bot/antigravity_ui.py",
    "vds_bot/bot.py",
    "vds_bot/bot_state.py",
    "vds_bot/console_service.py",
    "vds_bot/health_engine.py",
    "vds_bot/history.py",
    "vds_bot/instance_lock.py",
    "vds_bot/monitoring.py",
    "vds_bot/mqtt_dispatcher.py",
    "vds_bot/mqtt_gateway.py",
    "vds_bot/physical_button.py",
    "vds_bot/physical_ui.py",
    "vds_bot/player_manager.py",
    "vds_bot/power_flow.py",
    "vds_bot/power_scheduler.py",
    "vds_bot/power_state.py",
    "vds_bot/power_transitions.py",
    "vds_bot/power_ui.py",
    "vds_bot/power_unlock.py",
    "vds_bot/telegram_ui.py",
    "vds_bot/telegram_delivery.py",
    "vds_bot/telegram_poller.py",
    "vds_bot/tz.py",
    "vds_bot/ui_icons.py",
    "vds_bot/ui_markups.py",
    "vds_bot/ui_templates.py",
    "vds_bot/workspace_runner.py",
    "vds_bot/workspace_ui.py",
    "requirements.txt",
    "resources/icons.json",
    "vds_bot/routers/__init__.py",
    "vds_bot/routers/command_router.py",
    "vds_bot/routers/console_router.py",
    "vds_bot/routers/monitoring_router.py",
    "vds_bot/routers/physical_router.py",
    "vds_bot/routers/player_router.py",
    "vds_bot/routers/power_router.py",
    "vds_bot/routers/workspace_router.py",
    "vds_bot/routers/antigravity_router.py",
    "core/__init__.py",
    "core/command_auth.py",
    "core/premium_checker.py",
]


def release_source(filename):
    if filename == "core/__init__.py":
        return Path(__file__).resolve().parent / "vds_core_init.py"
    if filename in ("core/command_auth.py", "core/premium_checker.py", "resources/icons.json"):
        return LOCAL_DIR.parent / filename
    if filename.startswith("vds_bot/"):
        return LOCAL_DIR / filename.removeprefix("vds_bot/")
    return LOCAL_DIR / filename


def compute_manifest():
    manifest = {"timestamp": int(time.time()), "files": {}}
    for filename in MANIFEST_FILES:
        filepath = release_source(filename)
        if not filepath.exists():
            raise FileNotFoundError(f"Missing required release file: {filepath}")
        content = filepath.read_bytes()
        sha256 = hashlib.sha256(content).hexdigest()
        manifest["files"][filename] = {
            "size_bytes": len(content),
            "sha256": sha256,
        }
    return manifest


def get_bind_ip():
    try:
        import socket
        probe_ip = os.getenv("VDS_BIND_PROBE_IP") or os.getenv("VDS_HOST_IP") or "1.1.1.1"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((probe_ip, 80))
            return s.getsockname()[0]
    except Exception:
        return None


def run_ssh(cmd, check=True, input_bytes=None):
    ssh_args = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=10",
        VDS_HOST,
        cmd,
    ]
    res = subprocess.run(
        ssh_args,
        input=input_bytes,
        stdin=subprocess.DEVNULL if input_bytes is None else None,
        capture_output=True,
        text=False,
        timeout=30,
    )
    res.stdout = res.stdout.decode("utf-8", errors="replace") if isinstance(res.stdout, bytes) else (res.stdout or "")
    res.stderr = res.stderr.decode("utf-8", errors="replace") if isinstance(res.stderr, bytes) else (res.stderr or "")

    if res.returncode == 255:
        bind_ip = get_bind_ip()
        exclude_prefixes = tuple(
            p.strip() for p in os.getenv("VDS_BIND_SUBNET_EXCLUDE", "172.18.").split(",") if p.strip()
        )
        if bind_ip and (not exclude_prefixes or not bind_ip.startswith(exclude_prefixes)):
            retry_args = [
                "ssh",
                "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=accept-new",
                "-o", "ConnectTimeout=10",
                "-b", bind_ip,
                VDS_HOST,
                cmd,
            ]
            retry_res = subprocess.run(
                retry_args,
                input=input_bytes,
                stdin=subprocess.DEVNULL if input_bytes is None else None,
                capture_output=True,
                text=False,
                timeout=30,
            )
            retry_res.stdout = retry_res.stdout.decode("utf-8", errors="replace") if isinstance(retry_res.stdout, bytes) else (retry_res.stdout or "")
            retry_res.stderr = retry_res.stderr.decode("utf-8", errors="replace") if isinstance(retry_res.stderr, bytes) else (retry_res.stderr or "")
            if retry_res.returncode == 0:
                return retry_res
            combined_err = "\n".join(
                part for part in (
                    f"[primary exit={res.returncode}] {res.stderr.strip()}" if res.stderr.strip() else f"[primary exit={res.returncode}]",
                    f"[retry -b {bind_ip} exit={retry_res.returncode}] {retry_res.stderr.strip()}" if retry_res.stderr.strip() else f"[retry -b {bind_ip} exit={retry_res.returncode}]",
                )
            )
            retry_res.stderr = combined_err
            res = retry_res

    if check and res.returncode != 0:
        raise RuntimeError(
            f"SSH command failed ({res.returncode}):\n"
            f"Command: {cmd}\n"
            f"STDOUT: {res.stdout}\n"
            f"STDERR: {res.stderr}"
        )
    return res


def stage_release():
    manifest = compute_manifest()
    release_tag = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    remote_release_dir = f"{REMOTE_BASE}/releases/{release_tag}"

    print(f"[*] Staging Release: {release_tag}")
    run_ssh(f"mkdir -p {shlex.quote(f'{REMOTE_BASE}/releases')} && mkdir {shlex.quote(remote_release_dir)}")

    # Build tar in memory
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tar:
        for filename in MANIFEST_FILES:
            local_path = release_source(filename)
            tar.add(local_path, arcname=filename)
        manifest_bytes = json.dumps(manifest, indent=2).encode("utf-8")
        ti = tarfile.TarInfo(name="release_manifest.json")
        ti.size = len(manifest_bytes)
        ti.mtime = int(time.time())
        tar.addfile(ti, io.BytesIO(manifest_bytes))

    tar_buf.seek(0)
    # Extract on remote
    run_ssh(f"tar -xzf - -C {remote_release_dir}", input_bytes=tar_buf.getvalue())
    for filename in MANIFEST_FILES:
        print(f"  -> Uploaded {filename}")
    print("  -> Uploaded release_manifest.json")

    return release_tag, remote_release_dir, manifest


def verify_remote_hashes(remote_release_dir, expected_manifest, *, check_manifest_file=True):
    scope = "staging" if check_manifest_file else "production"
    print(f"[*] Verifying SHA-256 hashes on remote {scope}: {remote_release_dir}")
    expected_files_json = json.dumps(expected_manifest.get("files", {}), sort_keys=True)
    check_manifest_lit = "True" if check_manifest_file else "False"
    script = f"""
import hashlib, json, pathlib, sys
p = pathlib.Path({remote_release_dir!r})
expected_files = json.loads({expected_files_json!r})
errors = []
remote_files = {{}}
if {check_manifest_lit}:
    manifest_path = p / 'release_manifest.json'
    if not manifest_path.exists():
        errors.append('Missing release_manifest.json')
    else:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        remote_files = manifest.get('files', {{}})
        if sorted(remote_files.keys()) != sorted(expected_files.keys()):
            errors.append('Manifest file list mismatch against local expected_manifest')
for fn, meta in expected_files.items():
    fp = p / fn
    if not fp.exists():
        errors.append(f'Missing {{fn}}')
        continue
    h = hashlib.sha256(fp.read_bytes()).hexdigest()
    if h != meta.get('sha256'):
        errors.append(f'Hash mismatch for {{fn}}')
        continue
    if {check_manifest_lit}:
        remote_meta = remote_files.get(fn, {{}})
        if h != remote_meta.get('sha256'):
            errors.append(f'Manifest hash mismatch for {{fn}}')
if errors:
    print('ERRORS: ' + '; '.join(errors))
    sys.exit(1)
print('HASHES_VERIFIED_OK')
"""
    res = run_ssh(f"{REMOTE_BASE}/venv/bin/python -", input_bytes=script.encode("utf-8"))
    if "HASHES_VERIFIED_OK" not in res.stdout:
        raise RuntimeError(f"Remote hash verification failed:\n{res.stdout}\n{res.stderr}")
    print("  -> All remote file hashes match manifest exactly.")


def run_preflight(remote_release_dir):
    print(f"[*] Running preflight in isolated staging directory: {remote_release_dir}")

    # 1. Compileall
    compile_cmd = f"PYTHONPATH={remote_release_dir} {REMOTE_BASE}/venv/bin/python -m compileall -q {remote_release_dir}"
    run_ssh(compile_cmd)
    print("  -> compileall: OK")

    # 2. Strict import check with isolated PYTHONPATH
    import_cmd = (
        f"PYTHONPATH={remote_release_dir} {REMOTE_BASE}/venv/bin/python -c \""
        f"import sys; sys.path.insert(0, {remote_release_dir!r}); "
        f"from core.command_auth import sign_command_payload; from core.premium_checker import PremiumChecker; "
        f"from vds_bot import action_helpers, bot, bot_state, health_engine, history, monitoring, "
        f"mqtt_gateway, physical_button, physical_ui, power_flow, power_state, power_transitions, power_ui, power_unlock, telegram_ui, telegram_delivery, telegram_poller; "
        f"from vds_bot.routers import antigravity_router, command_router, console_router, monitoring_router, "
        f"physical_router, player_router, power_router, workspace_router; "
        f"print('ALL_MODULES_IMPORTED_OK')\""
    )
    res = run_ssh(import_cmd)
    if "ALL_MODULES_IMPORTED_OK" not in res.stdout:
        raise RuntimeError(f"Preflight import failed: {res.stdout} {res.stderr}")
    print("  -> Isolated import check: OK")


def build_service_restart_command():
    manifest_reader = (
        "import json, sys; from pathlib import Path; "
        "files = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))['files']; "
        "print('package' if 'vds_bot/bot.py' in files else 'flat' if 'bot.py' in files else '')"
    )
    drop_in = shlex.quote(f"{SYSTEMD_UNIT_DIR}/{SERVICE_NAME}.d")
    return "\n".join([
        f'RELEASE_LAYOUT=$("$REMOTE_DIR/venv/bin/python" -c {shlex.quote(manifest_reader)} "$RELEASE_DIR/release_manifest.json")',
        'case "$RELEASE_LAYOUT" in',
        '  package) ENTRYPOINT="-m vds_bot.bot" ;;',
        '  flat) ENTRYPOINT="$REMOTE_DIR/current/bot.py" ;;',
        '  *) echo "Release manifest has no bot entry point" >&2; exit 1 ;;',
        'esac',
        f'DROP_IN_DIR={drop_in}',
        'WORK_DIR="$REMOTE_DIR/current"',
        'EXEC_START="$REMOTE_DIR/venv/bin/python $ENTRYPOINT"',
        'mkdir -p "$DROP_IN_DIR"',
        'DROP_IN_FILE="$DROP_IN_DIR/90-release.conf"',
        'UNIT_BAK=""',
        'HAD_DROP_IN=0',
        'if [ -f "$DROP_IN_FILE" ]; then',
        '  HAD_DROP_IN=1',
        '  UNIT_BAK=$(mktemp "$DROP_IN_DIR/.release.conf.bak.XXXXXX")',
        '  cp -p "$DROP_IN_FILE" "$UNIT_BAK"',
        'fi',
        'UNIT_TMP=$(mktemp "$DROP_IN_DIR/.release.conf.XXXXXX")',
        'restore_drop_in_on_error() {',
        '  rc=$?',
        '  rm -f -- "$UNIT_TMP"',
        '  if [ "$rc" -ne 0 ]; then',
        '    if [ "$HAD_DROP_IN" -eq 1 ] && [ -n "$UNIT_BAK" ] && [ -f "$UNIT_BAK" ]; then',
        '      mv -fT "$UNIT_BAK" "$DROP_IN_FILE" || true',
        '    elif [ "$HAD_DROP_IN" -eq 0 ]; then',
        '      rm -f -- "$DROP_IN_FILE" || true',
        '    fi',
        '    systemctl daemon-reload >/dev/null 2>&1 || true',
        '  else',
        '    [ -n "$UNIT_BAK" ] && rm -f -- "$UNIT_BAK" || true',
        '  fi',
        '}',
        'trap restore_drop_in_on_error EXIT',
        'printf \'%s\\n\' "[Service]" "WorkingDirectory=$WORK_DIR" "ExecStart=" "ExecStart=$EXEC_START" > "$UNIT_TMP"',
        'chmod 0644 "$UNIT_TMP"',
        'mv -fT "$UNIT_TMP" "$DROP_IN_FILE"',
        'systemctl daemon-reload',
        f'LOADED_EXEC_START=$(systemctl show --property=ExecStart --value {SERVICE_NAME})',
        'case "$LOADED_EXEC_START" in',
        '  *"argv[]=$EXEC_START ;"*) ;;',
        '  *) echo "Unexpected systemd ExecStart: $LOADED_EXEC_START" >&2; exit 1 ;;',
        'esac',
        f'LOADED_WORK_DIR=$(systemctl show --property=WorkingDirectory --value {SERVICE_NAME})',
        'if [ -n "$LOADED_WORK_DIR" ] && [ "$LOADED_WORK_DIR" != "$WORK_DIR" ]; then',
        '  echo "Unexpected systemd WorkingDirectory: $LOADED_WORK_DIR" >&2; exit 1',
        'fi',
        f'systemctl restart {SERVICE_NAME}',
        'trap - EXIT',
        '[ -n "$UNIT_BAK" ] && rm -f -- "$UNIT_BAK" || true',
    ])


def rollback_to_previous(target_release=None):
    print("[!] INITIATING AUTOMATIC ROLLBACK...")
    if target_release:
        prev_release = str(target_release).strip()
    else:
        res = run_ssh(f"cat {REMOTE_BASE}/previous_release 2>/dev/null || echo ''", check=False)
        prev_release = res.stdout.strip()
    if not prev_release:
        print("[!] No previous_release tag found. Cannot rollback automatically.")
        return False

    prev_dir = f"{REMOTE_BASE}/releases/{prev_release}"
    print(f"[*] Rolling back to previous release: {prev_release} ({prev_dir})")

    quoted_prev = shlex.quote(prev_release)
    restore_script = (Path(__file__).resolve().parent / "restore_release.py").read_bytes()
    restore_cmd = (
        "set -e\n"
        f"REMOTE_DIR={shlex.quote(REMOTE_BASE)}\n"
        f"RELEASE_DIR={shlex.quote(prev_dir)}\n"
        f'"$REMOTE_DIR/venv/bin/python" - "$REMOTE_DIR" {quoted_prev} && '
        '(chown -R root:pccontrol "$RELEASE_DIR" 2>/dev/null || true) && '
        'find "$RELEASE_DIR" -type d -exec chmod 0755 {} + && '
        'find "$RELEASE_DIR" -type f -exec chmod 0644 {} + && '
        "{\n" + build_service_restart_command() + "\n}"
    )
    run_ssh(restore_cmd, input_bytes=restore_script)
    time.sleep(3)

    status_res = run_ssh("systemctl is-active pc-control-bot.service", check=False)
    if status_res.stdout.strip() == "active":
        print(f"[✓] Rollback successful! Restored release {prev_release} is active.")
        return True
    else:
        print(f"[!] Rollback service check failed! Status: {status_res.stdout}")
        return False


def _resolve_release_link_target(remote_base: str, remote_release_dir: str) -> str:
    try:
        rel = PurePosixPath(remote_release_dir).relative_to(PurePosixPath(remote_base)).as_posix()
        return remote_release_dir if rel == "." else rel
    except ValueError:
        return remote_release_dir


def build_deploy_command(
    release_tag,
    remote_release_dir,
    *,
    prev_tag="",
    remote_base=REMOTE_BASE,
    manifest_files=None,
    restart_cmd=None,
):
    del manifest_files  # Kept for signature compatibility; activation swaps the full release directory.
    link_target = _resolve_release_link_target(remote_base, remote_release_dir)
    lines = [
        "set -e",
        f"REMOTE_DIR={shlex.quote(remote_base)}",
        f"RELEASE_DIR={shlex.quote(remote_release_dir)}",
        f"LINK_TARGET={shlex.quote(link_target)}",
        'if [ ! -f "$RELEASE_DIR/release_manifest.json" ]; then',
        '  echo "Missing release_manifest.json in $RELEASE_DIR" >&2; exit 1',
        'fi',
        'if [ -e "$REMOTE_DIR/current" ] && [ ! -L "$REMOTE_DIR/current" ]; then',
        '  echo "Refusing to overwrite non-symlink $REMOTE_DIR/current" >&2; exit 1',
        'fi',
        '(chown -R root:pccontrol "$RELEASE_DIR" 2>/dev/null || true)',
        'find "$RELEASE_DIR" -type d -exec chmod 0755 {} +',
        'find "$RELEASE_DIR" -type f -exec chmod 0644 {} +',
        'LINK_TMP=$(mktemp "$REMOTE_DIR/.current.tmp.XXXXXX")',
        'rm -f "$LINK_TMP"',
        'trap \'rm -f -- "$LINK_TMP"\' EXIT',
        'ln -s "$LINK_TARGET" "$LINK_TMP"',
        'mv -Tf "$LINK_TMP" "$REMOTE_DIR/current"',
        'trap - EXIT',
    ]
    if prev_tag:
        lines.extend([
            'PREV_TMP=$(mktemp "$REMOTE_DIR/.previous_release.tmp.XXXXXX")',
            f'printf \'%s\\n\' {shlex.quote(prev_tag)} > "$PREV_TMP"',
            'chmod 0644 "$PREV_TMP"',
            'mv -f "$PREV_TMP" "$REMOTE_DIR/previous_release"',
        ])
    lines.extend([
        'CURR_TMP=$(mktemp "$REMOTE_DIR/.current_release.tmp.XXXXXX")',
        f'printf \'%s\\n\' {shlex.quote(release_tag)} > "$CURR_TMP"',
        'chmod 0644 "$CURR_TMP"',
        'mv -f "$CURR_TMP" "$REMOTE_DIR/current_release"',
        'echo "DEPLOY_START_TS=$(date +%s)"',
        build_service_restart_command() if restart_cmd is None else restart_cmd,
    ])
    return "\n".join(lines)


def deploy_and_verify(release_tag, remote_release_dir, expected_manifest=None):
    print(f"[*] Deploying release {release_tag} to production...")

    # Read current release tag in memory first; write previous_release only after atomic swap succeeds.
    current_tag_res = run_ssh(f"cat {REMOTE_BASE}/current_release 2>/dev/null || echo ''", check=False)
    prev_tag = current_tag_res.stdout.strip()

    deploy_cmd = build_deploy_command(
        release_tag,
        remote_release_dir,
        prev_tag=prev_tag,
    )
    try:
        deploy_res = run_ssh(deploy_cmd)
    except Exception as deploy_err:
        print(f"[!] Deployment failed during symlink swap/restart: {deploy_err}")
        try:
            run_ssh(f"rm -f {shlex.quote(REMOTE_BASE)}/.current.tmp.*", check=False)
        except Exception:
            pass
        if prev_tag:
            try:
                rollback_to_previous(target_release=prev_tag)
            except Exception as rb_err:
                print(f"[!] Emergency rollback after swap failure also failed: {rb_err}")
        raise RuntimeError(f"Deployment failed during symlink swap/restart: {deploy_err}") from deploy_err
    since_ts = ""
    for line in deploy_res.stdout.splitlines():
        if line.startswith("DEPLOY_START_TS="):
            since_ts = line.split("=", 1)[1].strip()
            break
    if expected_manifest is not None:
        try:
            verify_remote_hashes(f"{REMOTE_BASE}/current", expected_manifest, check_manifest_file=False)
        except Exception as verify_err:
            print(f"[!] Post-swap production hash check FAILED: {verify_err}")
            if prev_tag:
                try:
                    rollback_to_previous(target_release=prev_tag)
                except Exception as rb_err:
                    print(f"[!] Emergency rollback after hash verification failure also failed: {rb_err}")
            else:
                rollback_to_previous(target_release=None)
            raise RuntimeError(f"Deployment failed post-swap hash check: {verify_err}") from verify_err
    print("  -> Production files updated atomically & service restart signal sent")

    # Post-deployment health verification over 15 seconds
    print("[*] Monitoring service post-deployment health (15s multi-check)...")
    recent_logs = ""
    mqtt_ready = False
    rolled_back = False
    since_arg = f"--since @{since_ts}" if since_ts.isdigit() else "-n 50"
    try:
        for check_sec in (3, 6, 6):
            time.sleep(check_sec)
            status_res = run_ssh("systemctl is-active pc-control-bot.service", check=False)
            is_active = status_res.stdout.strip()
            print(f"  -> Service is-active check (+{check_sec}s): {is_active}")

            if is_active != "active":
                print("[!] Health check FAILED: service is not active.")
                rolled_back = True
                rollback_to_previous(target_release=prev_tag or None)
                raise RuntimeError(f"Deployment failed post-check: service is {is_active}")

            logs_res = run_ssh(f"journalctl -u pc-control-bot.service {since_arg} -n 50 --no-pager", check=False)
            recent_logs = logs_res.stdout

            if "Traceback (most recent call last):" in recent_logs:
                print(f"  -> Recent journal logs:\n{recent_logs}")
                print("[!] Health check FAILED: Traceback found in service logs!")
                rolled_back = True
                rollback_to_previous(target_release=prev_tag or None)
                raise RuntimeError("Deployment failed post-check: Traceback detected in service logs")

            if "MQTT connected successfully" in recent_logs:
                mqtt_ready = True
    except Exception as check_err:
        if rolled_back:
            raise
        print(f"[!] Health verification aborted due to SSH/check error: {check_err}")
        rollback_to_previous(target_release=prev_tag or None)
        raise RuntimeError(f"Deployment failed post-check: {check_err}") from check_err

    print(f"  -> Recent journal logs (verified):\n{recent_logs}")

    if mqtt_ready:
        print(f"\n[SUCCESS] Release {release_tag} successfully deployed and verified!")
    else:
        print(
            f"\n[WARN] Release {release_tag}: process is active, "
            "but MQTT readiness was NOT confirmed within verification window."
        )


def diff_remote():
    import difflib
    print("[*] Comparing local vds_bot/ with remote VDS production...")
    has_diff = False
    for filename in MANIFEST_FILES:
        local_path = release_source(filename)
        local_bytes = local_path.read_bytes() if local_path.exists() else b""
        local_hash = hashlib.sha256(local_bytes).hexdigest()

        res_hash = run_ssh(f"sha256sum {REMOTE_CURRENT}/{filename} 2>/dev/null || echo ''", check=False)
        parts = res_hash.stdout.strip().split()
        remote_hash = parts[0] if parts else ""

        if local_hash != remote_hash:
            has_diff = True
            print(f"\n[DIFF] Differences detected in {filename} (local: {local_hash[:8]}, remote: {remote_hash[:8] or 'missing'}):")
            res_content = run_ssh(f"cat {REMOTE_CURRENT}/{filename} 2>/dev/null || echo ''", check=False)
            remote_text = res_content.stdout.replace("\r\n", "\n")
            local_text = local_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
            diff = list(difflib.unified_diff(
                remote_text.splitlines(keepends=True),
                local_text.splitlines(keepends=True),
                fromfile=f"remote:{REMOTE_CURRENT}/{filename}",
                tofile=f"local:{filename}",
                n=3,
            ))
            sys.stdout.writelines(diff)
    if not has_diff:
        print("[✓] All files are 100% in sync with VDS production!")


def pull_remote():
    print("[*] Pulling latest code from VDS production into local vds_bot/...")
    downloaded = {}
    failed = []
    for filename in MANIFEST_FILES:
        res = run_ssh(f"cat {shlex.quote(f'{REMOTE_CURRENT}/{filename}')}", check=False)
        if res.returncode == 0 and res.stdout is not None:
            downloaded[filename] = res.stdout.replace("\r\n", "\n").encode("utf-8")
        else:
            failed.append(filename)
            print(f"  [!] Failed to fetch remote {filename} (exit={res.returncode})")
    if failed:
        raise RuntimeError(f"Pull aborted before writing local files; failed: {', '.join(failed)}")

    for filename, payload_bytes in downloaded.items():
        local_path = release_source(filename)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = local_path.with_name(f".{local_path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
        try:
            tmp_path.write_bytes(payload_bytes)
            tmp_path.replace(local_path)
        finally:
            tmp_path.unlink(missing_ok=True)
        print(f"  -> Updated local {filename}")
    print("[✓] Local vds_bot/ successfully updated from VDS.")


def service_status():
    print("[*] Checking VDS pc-control-bot service status...")
    status_res = run_ssh("systemctl status pc-control-bot.service --no-pager", check=False)
    print(status_res.stdout)
    logs_res = run_ssh("journalctl -u pc-control-bot.service -n 25 --no-pager", check=False)
    print("\n--- Recent Journal Logs ---")
    print(logs_res.stdout)


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "check"
    manifest = compute_manifest() if action in ("check", "stage", "deploy", "diff") else {}

    if action == "check":
        print("Release Manifest (local):")
        print(json.dumps(manifest, indent=2))
        print("\nAll local release files exist and are valid.")

    elif action == "diff":
        diff_remote()

    elif action == "pull":
        pull_remote()

    elif action == "status":
        service_status()

    elif action == "rollback":
        if not rollback_to_previous():
            sys.exit(1)

    elif action == "stage":
        release_tag, remote_dir, m = stage_release()
        verify_remote_hashes(remote_dir, m)
        run_preflight(remote_dir)
        print(f"\n[INFO] Staged and verified at {remote_dir}. Run with 'deploy' to activate.")

    elif action == "deploy":
        release_tag, remote_dir, m = stage_release()
        verify_remote_hashes(remote_dir, m)
        run_preflight(remote_dir)
        deploy_and_verify(release_tag, remote_dir, expected_manifest=m)

    else:
        print(f"Unknown action: {action}")
        print("Supported actions: check, diff, pull, status, stage, deploy, rollback")
        sys.exit(1)
