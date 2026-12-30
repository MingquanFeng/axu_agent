"""桌面托管运行时的 PyInstaller 入口，从宿主接收本次启动凭证。"""

import os
import re
import signal
import threading
import time


def _start_parent_watchdog() -> None:
    """父进程（Tauri 宿主）异常退出或被 SIGTERM 终止后，主动优雅退出以释放调度器锁。"""
    if os.name != "posix":
        return
    initial_ppid = os.getppid()
    if initial_ppid <= 1:
        return

    def _watch() -> None:
        while True:
            time.sleep(2.0)
            if os.getppid() != initial_ppid:
                os.kill(os.getpid(), signal.SIGTERM)
                return

    threading.Thread(target=_watch, name="axu-parent-watchdog", daemon=True).start()


if __name__ == "__main__":
    # 在 runtime 导入配置和读取 .env 前取出凭证，避免配置覆盖或后续子进程继承。
    token = os.environ.pop("AUTOMATION_AGENT_SIDECAR_TOKEN", "")
    readiness = os.environ.pop("AUTOMATION_AGENT_SIDECAR_READINESS", "")
    if not all(re.fullmatch(r"[0-9a-f]{64}", value) for value in (token, readiness)):
        raise SystemExit("缺少有效的桌面运行时启动凭证，请从桌面应用启动。")
    _start_parent_watchdog()

    from runtime.__main__ import main

    main(desktop_credentials=(token, readiness))
