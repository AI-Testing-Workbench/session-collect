"""从 testagent 进程环境变量提取 Basic 凭据（Windows 兜底方案）。

背景：旧版 testagent.exe（如 2026-09-15 构建）没有 ``GET /testagent/server/auth``
自举接口，但服务端仍要求 Basic 认证。密码由扩展在 spawn ``testagent.exe serve``
时注入子进程环境变量 ``OPENCODE_SERVER_PASSWORD``（用户名
``OPENCODE_SERVER_USERNAME``，默认 ``opencode``）。

因此当自举接口不可用（404 / 401 / 403）时，可以：

1. 用 ``netstat -ano`` 找到监听 agent 端口的进程 PID；
2. 用 ``NtQueryInformationProcess`` + ``ReadProcessMemory`` 读出该进程的环境块；
3. 取 ``OPENCODE_SERVER_PASSWORD`` 拼成 Basic 凭据。

只在 Windows 上实现；其它平台返回 ``None``。凭据只保存在内存中，日志仅输出
长度与掩码，不输出明文。
"""

from __future__ import annotations

import base64
import logging
import os
import re
import subprocess
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_NETSTAT_LINE = re.compile(
    r"^\s*TCP\s+(\S+?):(?P<port>\d+)\s+\S+\s+(?P<state>\S+)\s+(?P<pid>\d+)\s*$",
    re.MULTILINE,
)


def agent_port(base_url: str) -> int:
    """从 agent base_url 解析端口（缺省 80）。"""

    parsed = urlparse(base_url)
    return parsed.port or (443 if parsed.scheme == "https" else 80)


def basic_credentials(username: str, password: str) -> str:
    """拼 ``Basic base64(user:pass)`` 头。"""

    raw = f"{username}:{password}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _parse_listening_pids(netstat_output: str, port: int) -> list[int]:
    """解析 ``netstat -ano`` 输出，返回监听指定端口的 PID（去重保序）。"""

    pids: list[int] = []
    for match in _NETSTAT_LINE.finditer(netstat_output):
        if int(match.group("port")) != port:
            continue
        if match.group("state").upper() != "LISTENING":
            continue
        pid = int(match.group("pid"))
        if pid and pid not in pids:
            pids.append(pid)
    return pids


def _run_netstat() -> str:
    """执行 ``netstat -ano -p TCP`` 并把输出解码为文本。

    中文 Windows 的控制台输出是 GBK，直接 ``text=True`` 会按 UTF-8 解码报错，
    因此拿原始字节后按 utf-8 → gbk → latin-1 逐级回退。
    """

    try:
        result = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("执行 netstat 失败，无法按端口定位 agent 进程: %s", exc)
        return ""
    raw = result.stdout or b""
    for encoding in ("utf-8", "gbk", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return ""


def _listening_pids(port: int) -> list[int]:
    return _parse_listening_pids(_run_netstat(), port)


def _read_process_env(pid: int) -> dict[str, str] | None:
    """读取指定 Windows 进程的环境变量块（仅 x64）。"""

    if os.name != "nt" or os.environ.get("PROCESSOR_ARCHITECTURE", "").find("64") < 0:
        return None

    import ctypes

    kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll.dll", use_last_error=True)
    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010

    handle = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not handle:
        logger.debug("OpenProcess(%s) 失败: %s", pid, ctypes.get_last_error())
        return None

    class _PBI(ctypes.Structure):
        _fields_ = [
            ("reserved1", ctypes.c_void_p),
            ("peb_base_address", ctypes.c_void_p),
            ("reserved2", ctypes.c_void_p * 2),
            ("unique_process_id", ctypes.c_void_p),
            ("reserved3", ctypes.c_void_p),
        ]

    try:
        pbi = _PBI()
        if ntdll.NtQueryInformationProcess(handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), None):
            return None
        peb = pbi.peb_base_address
        if not peb:
            return None

        def _read(address: int, size: int) -> bytes | None:
            buffer = ctypes.create_string_buffer(size)
            read = ctypes.c_size_t()
            if not kernel32.ReadProcessMemory(handle, ctypes.c_void_p(address), buffer, size, ctypes.byref(read)):
                return None
            return buffer.raw[: read.value]

        params_raw = _read(peb + 0x20, 8)  # PEB->ProcessParameters (x64)
        if not params_raw:
            return None
        params = int.from_bytes(params_raw, "little")
        env_ptr_raw = _read(params + 0x80, 8)  # RTL_USER_PROCESS_PARAMETERS->Environment
        env_size_raw = _read(params + 0x3F0, 8)  # ->EnvironmentSize (x64)
        if not env_ptr_raw or not env_size_raw:
            return None
        env_ptr = int.from_bytes(env_ptr_raw, "little")
        env_size = int.from_bytes(env_size_raw, "little")
        if not 0 < env_size < 1_000_000:
            env_size = 65536
        env_raw = _read(env_ptr, env_size)
        if not env_raw:
            return None

        env: dict[str, str] = {}
        for item in env_raw.decode("utf-16-le", errors="ignore").split("\x00"):
            key, sep, value = item.partition("=")
            if sep and key:
                env[key] = value
        return env
    except Exception as exc:  # noqa: BLE001 - 进程可能已退出/权限变化
        logger.debug("读取进程 %s 环境块失败: %s", pid, exc)
        return None
    finally:
        kernel32.CloseHandle(handle)


def find_sandbox_id(base_url: str, env_keys: tuple[str, ...]) -> str | None:
    """从监听 ``base_url`` 端口的 testagent 进程环境变量里取沙箱 ID。

    平台启动 testagent 时通常会把 ``TESTAGENT_CLOUD_SERVICE_ID`` 之类的变量注入
    子进程环境；采集服务自身没配时，可以复用同一份值，避免 sandboxId 为空导致
    写库接口 400。仅 Windows 可用，失败返回 ``None``。
    """

    if os.name != "nt":
        return None
    port = agent_port(base_url)
    pids = _listening_pids(port)
    if not pids:
        logger.debug("端口 %d 上没有找到监听进程，无法读取沙箱 ID", port)
        return None
    for pid in pids:
        env = _read_process_env(pid)
        if not env:
            continue
        for key in env_keys:
            value = (env.get(key) or "").strip()
            if value:
                logger.info("已从进程 %s 的环境变量 %s 读取到沙箱 ID", pid, key)
                return value
    logger.debug("进程 %s 中未发现沙箱 ID 变量 %s", pids, env_keys)
    return None


def find_server_credentials(base_url: str) -> str | None:
    """定位监听 ``base_url`` 端口的 testagent 进程并提取 Basic 凭据头。

    成功返回 ``"Basic <base64(user:pass)>"``；失败（非 Windows / 进程不存在 /
    未注入密码变量）返回 ``None``。
    """

    if os.name != "nt":
        logger.debug("仅支持在 Windows 上从进程环境变量读取凭据")
        return None

    port = agent_port(base_url)
    pids = _listening_pids(port)
    if not pids:
        logger.warning("端口 %d 上没有找到监听进程，无法读取 agent 凭据", port)
        return None

    for pid in pids:
        env = _read_process_env(pid)
        if not env:
            continue
        password = env.get("OPENCODE_SERVER_PASSWORD")
        if not password:
            continue
        username = env.get("OPENCODE_SERVER_USERNAME") or "opencode"
        logger.info(
            "已从进程 %s 的环境变量读取到 OPENCODE_SERVER_PASSWORD（len=%d，username=%s）",
            pid,
            len(password),
            username,
        )
        return basic_credentials(username, password)

    logger.warning("进程 %s 中未发现 OPENCODE_SERVER_PASSWORD，无法兜底取凭据", pids)
    return None
