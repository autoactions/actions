"""Prepare, collect and finalize the isolated GitHub Agent Task result."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

KEY_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
RUN_PATTERN = re.compile(r"^[0-9]{1,20}$")
STAGES = {"validate", "authenticate", "analyze", "persist", "complete"}
STATUSES = {"succeeded", "failed", "unknown"}


def result(status, stage, summary, reason="", resume_condition=""):
    return {
        "status": status, "stage": stage, "summary": summary,
        "reason": reason, "resume_condition": resume_condition,
    }


def result_path():
    temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    path = Path(os.environ["TASK_RESULT_FILE"])
    if path.parent.resolve() != temp or path.is_symlink():
        raise ValueError("result_file_invalid")
    return path


def write_result(value):
    path = result_path()
    if os.path.lexists(path):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("result_file_invalid")

    # github_action.py serializes the signed envelope with ensure_ascii=True.
    # Bound that exact representation, not only the UTF-8 result-file size.
    attempt_id = "00000000-0000-4000-8000-000000000000"

    def payload_size(candidate):
        return len(json.dumps(
            {"attemptId": attempt_id, "result": candidate},
            separators=(",", ":"),
        ).encode("utf-8"))

    if payload_size(value) > 4096:
        summary = value["summary"]
        low, high = 0, len(summary)
        while low < high:
            middle = (low + high + 1) // 2
            candidate = {**value, "summary": summary[:middle]}
            if payload_size(candidate) <= 4096:
                low = middle
            else:
                high = middle - 1
        value = {**value, "summary": summary[:low]}
    if payload_size(value) > 4096:
        raise ValueError("result_payload_too_large")

    path.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.chmod(path, 0o600)


def output(name, value):
    target = Path(os.environ["GITHUB_OUTPUT"])
    if target.is_symlink():
        raise ValueError("output_file_invalid")
    with target.open("a", encoding="utf-8") as stream:
        stream.write(name + "=" + value + "\n")


def valid_result(value):
    required = {"status", "stage", "summary", "reason", "resume_condition"}
    return (
        isinstance(value, dict) and set(value) == required and
        value.get("status") in STATUSES and value.get("stage") in STAGES and
        isinstance(value.get("summary"), str) and len(value["summary"]) <= 3000 and
        isinstance(value.get("reason"), str) and len(value["reason"]) <= 120 and
        isinstance(value.get("resume_condition"), str) and len(value["resume_condition"]) <= 120
    )


def prepare():
    write_result(result(
        "unknown", "analyze", "Agent 执行结果尚未确认。",
        "agent_result_missing", "检查 GitHub Run 记录后再决定是否重试",
    ))
    if os.environ.get("PI_AGENT_SANDBOX_OUTCOME") != "success":
        write_result(result("failed", "validate", "无法建立隔离的只读 Agent 执行环境。",
                            "agent_sandbox_unavailable", "检查 Runner 用户和目录权限后重试"))
        output("cache_ready", "false")
        return

    task = os.environ.get("PI_AGENT_TASK", "").strip()
    if not task or len(task) > 4000 or len(task.encode("utf-8")) > 12000:
        write_result(result("failed", "validate", "任务描述为空或超过允许长度。",
                            "task_input_invalid", "缩短任务描述后重试"))
        output("cache_ready", "false")
        return

    key = os.environ.get("PI_AGENT_CACHE_KEY", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if not KEY_PATTERN.fullmatch(key):
        write_result(result("failed", "validate", "缺少现有认证缓存加密密钥，无法安全保存 Codex 登录状态。",
                            "auth_cache_key_unavailable", "确认仓库现有 SESSION_CACHE_KEY 已配置后重试"))
        output("cache_ready", "false")
        return
    legacy = os.environ.get("PI_AGENT_CACHE_KEY_LEGACY", "")
    if legacy and (
        not KEY_PATTERN.fullmatch(legacy) or
        bytes.fromhex(legacy) != bytes.fromhex(key)
    ):
        write_result(result("failed", "validate", "主缓存密钥与兼容密钥不一致，未读取或覆盖已有认证缓存。",
                            "auth_cache_key_mismatch", "核对 SESSION_CACHE_KEY 与 SESSION_BROWSER_CACHE_KEY 后重试"))
        output("cache_ready", "false")
        return
    if not RUN_PATTERN.fullmatch(run_id) or not re.fullmatch(r"[0-9]{1,10}", attempt):
        write_result(result("failed", "validate", "无法确认 GitHub Run 身份，未启动 Agent。",
                            "run_identity_invalid", "重新运行任务"))
        output("cache_ready", "false")
        return

    agent_uid = int(os.environ["PI_AGENT_UID"])
    cache_file = Path(os.environ["PI_AGENT_AUTH_CACHE_FILE"])
    output_dir = Path(os.environ["PI_AGENT_OUTPUT_DIR"])
    cache_info = cache_file.parent.lstat()
    output_info = output_dir.lstat()
    if (not stat.S_ISDIR(cache_info.st_mode) or cache_info.st_uid != os.getuid() or
            cache_info.st_gid != os.getgid() or stat.S_IMODE(cache_info.st_mode) != 0o750 or
            not stat.S_ISDIR(output_info.st_mode) or output_info.st_uid != os.getuid() or
            output_info.st_gid != os.getgid() or stat.S_IMODE(output_info.st_mode) != 0o770):
        write_result(result("failed", "validate", "隔离执行目录权限与预期不符。",
                            "agent_sandbox_invalid", "重新运行任务"))
        output("cache_ready", "false")
        return

    key_id = hashlib.sha256(bytes.fromhex(key)).hexdigest()[:32]
    prefix = "pi-codex-auth-v1-" + key_id + "-"
    output("cache_prefix", prefix)
    output("cache_key", prefix + run_id + "-" + attempt)
    output("cache_ready", "true")


def collect():
    output_dir_path = Path(os.environ["PI_AGENT_OUTPUT_DIR"])
    agent_uid = int(os.environ["PI_AGENT_UID"])
    output_info = output_dir_path.lstat()
    if (not stat.S_ISDIR(output_info.st_mode) or output_info.st_uid != os.getuid() or
            output_info.st_gid != os.getgid() or stat.S_IMODE(output_info.st_mode) != 0o770):
        raise ValueError("agent_output_directory_invalid")
    output_dir = output_dir_path.resolve(strict=True)
    if output_dir != output_dir_path.absolute():
        raise ValueError("agent_output_directory_invalid")
    cache_file = Path(os.environ["PI_AGENT_AUTH_CACHE_FILE"])
    generation = os.environ["PI_AGENT_CACHE_GENERATION"]
    agent_outcome = os.environ.get("PI_AGENT_STEP_OUTCOME", "")
    staged_result = output_dir / "agent-result.json"
    staged_cache = output_dir / "auth-next.enc"

    value = result("unknown", "analyze", "Agent 结果文件缺失，无法确认分析是否完成。",
                   "agent_result_missing", "检查 GitHub Run 日志后再决定是否重试")
    if agent_outcome == "success" and os.path.lexists(staged_result):
        info = staged_result.lstat()
        if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
                info.st_uid == agent_uid and info.st_gid == os.getgid() and
                stat.S_IMODE(info.st_mode) == 0o640 and info.st_size <= 4096):
            try:
                candidate = json.loads(staged_result.read_text(encoding="utf-8"))
                if valid_result(candidate):
                    value = candidate
            except Exception:
                pass

    cache_ready = False
    if os.path.lexists(staged_cache):
        info = staged_cache.lstat()
        key = os.environ.get("PI_AGENT_CACHE_KEY", "")
        if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
                info.st_uid == agent_uid and info.st_gid == os.getgid() and
                stat.S_IMODE(info.st_mode) == 0o640 and 64 <= info.st_size <= 16384 and
                KEY_PATTERN.fullmatch(key)):
            verify_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": os.environ.get("HOME", "/tmp"),
                "PI_AGENT_CACHE_KEY": key,
                "PI_AGENT_STAGED_CACHE_FILE": str(staged_cache),
                "PI_AGENT_CACHE_GENERATION": generation,
            }
            verify = Path(__file__).resolve().parents[1] / "agent" / "verify-auth-cache.mjs"
            checked = subprocess.run(
                ["node", str(verify)], env=verify_env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=15, check=False,
            )
            if checked.returncode == 0:
                temporary = cache_file.parent / "auth-next.tmp"
                if os.path.lexists(temporary):
                    raise ValueError("cache_staging_collision")
                with staged_cache.open("rb") as source, temporary.open("xb") as target:
                    shutil.copyfileobj(source, target)
                os.chmod(temporary, 0o600)
                os.replace(temporary, cache_file)
                os.chmod(cache_file, 0o600)
                cache_ready = True

    if not cache_ready and value["status"] == "succeeded":
        value = result("unknown", "persist", "分析已完成，但刷新后的 Codex 登录状态未能验证并保存。",
                       "auth_cache_stage_unavailable", "检查认证缓存后再运行下一次任务")
    write_result(value)
    output("auth_cache_ready", "true" if cache_ready else "false")


def finalize():
    path = result_path()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not valid_result(value):
            raise ValueError("invalid_result")
    except Exception:
        value = result("unknown", "analyze", "Agent 结果文件缺失或格式无效，无法确认执行结果。",
                       "agent_result_invalid", "检查 GitHub Run 记录后再决定是否重试")

    prepare = os.environ.get("PI_AGENT_PREPARE_OUTCOME", "")
    sandbox = os.environ.get("PI_AGENT_SANDBOX_OUTCOME", "")
    restore = os.environ.get("AUTH_CACHE_RESTORE_OUTCOME", "")
    permissions = os.environ.get("PI_AGENT_CACHE_PERMISSIONS_OUTCOME", "")
    node_setup = os.environ.get("PI_AGENT_NODE_SETUP_OUTCOME", "")
    install = os.environ.get("PI_AGENT_INSTALL_OUTCOME", "")
    agent = os.environ.get("PI_AGENT_STEP_OUTCOME", "")
    collect_outcome = os.environ.get("PI_AGENT_COLLECT_OUTCOME", "")
    cache_ready = os.environ.get("PI_AGENT_CACHE_READY", "") == "true"
    save = os.environ.get("AUTH_CACHE_SAVE_OUTCOME", "")

    if prepare == "failure":
        value = result("failed", "validate", "无法初始化 Agent Task 执行状态，未启动分析。",
                       "agent_task_prepare_failed", "检查 GitHub Run 日志后重试")
    elif sandbox == "failure":
        value = result("failed", "validate", "无法建立隔离的只读 Agent 执行环境。",
                       "agent_sandbox_unavailable", "检查 Runner 用户和目录权限后重试")
    elif restore == "failure":
        value = result("failed", "authenticate", "无法读取加密的 Codex 登录缓存，Agent 未继续执行。",
                       "auth_cache_restore_unavailable", "检查 GitHub Actions Cache 后重试")
    elif permissions == "failure":
        value = result("failed", "authenticate", "无法为隔离 Agent 安全读取加密登录缓存。",
                       "auth_cache_permissions_failed", "检查缓存文件权限后重试")
    elif node_setup == "failure":
        value = result("failed", "validate", "未能准备 Pi Agent 所需的 Node.js 运行环境。",
                       "pi_runtime_setup_failed", "检查 Node.js 运行环境后重试")
    elif install == "failure":
        value = result("failed", "validate", "Pi Agent 依赖安装失败，未执行分析。",
                       "pi_sdk_install_failed", "检查依赖安装日志后重试")
    elif collect_outcome == "failure" and value["status"] == "succeeded":
        value = result("unknown", "persist", "Agent 结果或认证缓存未能安全收集。",
                       "agent_result_collection_unconfirmed", "检查 GitHub Run 日志后再运行")
    elif cache_ready and save != "success":
        if value["status"] == "succeeded":
            value = result("unknown", "persist",
                           "分析已完成，但无法确认刷新后的 Codex 登录状态已保存。",
                           "auth_cache_save_unconfirmed", "检查 GitHub Actions Cache 后再运行下一次任务")
        else:
            value = {
                **value,
                "summary": value["summary"] + " 登录状态保存未确认。",
            }
    elif agent == "failure" and value["status"] == "succeeded":
        value = result("unknown", "analyze", "Agent 进程异常结束，不能确认分析结果完整。",
                       "agent_process_unconfirmed", "检查 GitHub Run 日志后再决定是否重试")
    write_result(value)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "prepare":
        prepare()
    elif mode == "collect":
        collect()
    elif mode == "finalize":
        finalize()
    else:
        raise SystemExit("invalid_operation")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("Pi Agent Task protocol operation failed", file=sys.stderr)
        raise SystemExit(1)
