#!/usr/bin/env python3
"""真实浏览器验收：中断后的服务端 RunState 可在关闭标签页后继续。

流程：真实注册登录 → stub provider 先执行写任务工具再输出长回答 → 确认任务已落库并产生部分输出
→ 直接关闭仍在生成的标签页 → 等运行变为 interrupted → 同 context 新开页 → 恢复气泡出现 → 点继续
→ 断言回答续完且工具副作用仍只发生一次。
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.sync_api import sync_playwright
from stub_provider import _StubHandler

ROOT = Path(__file__).resolve().parents[2]


class _QuietStubHandler(_StubHandler):
    def _send_stream(self, turn):
        try:
            super()._send_stream(turn)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            self.close_connection = True


def choose_port() -> int:
    while True:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        if port != 8765:
            return port


def wait_for(url: str, timeout: float = 40) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                if response.status == 200:
                    return
        except Exception:
            pass
        time.sleep(0.1)
    raise RuntimeError("server did not become ready")


def task_count(db_path: Path, title: str) -> int:
    with sqlite3.connect(db_path) as connection:
        row = connection.execute(
            "SELECT COUNT(*) FROM tasks WHERE title = ?", (title,)
        ).fetchone()
    return int(row[0]) if row else 0


def get_run(base_url: str, token: str, run_id: str) -> tuple[int, dict]:
    request = urllib.request.Request(
        f"{base_url}/api/chat/runs/{run_id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as response:
        return response.code, json.loads(response.read().decode("utf-8") or "{}")


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="momentum-chat-resume-"))
    db_path = workdir / "isolated.sqlite3"
    app_port = choose_port()
    stub_port = choose_port()
    origin = f"http://127.0.0.1:{app_port}"
    task_title = f"续跑只建一次-{secrets.token_hex(3)}"

    stub = ThreadingHTTPServer(("127.0.0.1", stub_port), _QuietStubHandler)
    stub.requests = []
    long_text = "正在生成一段很长的回答" * 12
    stub.script = [
        {"tool": {"name": "create_task", "arguments": {"title": task_title}}},
        {
            "text": long_text,
            "pieces": [long_text[i:i + 4] for i in range(0, len(long_text), 4)],
            "delay": 0.12,
        },
        {"text": "继续后的最终回答", "pieces": ["继续后的", "最终回答"]},
        {"text": "继续后的最终回答", "pieces": ["继续后的", "最终回答"]},
    ]
    threading.Thread(target=stub.serve_forever, daemon=True).start()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    env.pop("MOMENTUM_DATABASE_URL", None)
    env["MOMENTUM_API_KEY"] = "stub-key"
    env["MOMENTUM_BASE_URL"] = f"http://127.0.0.1:{stub_port}/v1"
    env["MOMENTUM_MODEL"] = "stub-model"
    env["MOMENTUM_PROVIDER"] = "openai"
    env["MOMENTUM_DISABLE_TRACING"] = "true"
    env.pop("OPENAI_API_KEY", None)
    env.pop("OPENAI_BASE_URL", None)
    process = subprocess.Popen(
        [sys.executable, "-m", "momentum_agent", "--db", f"sqlite:///{db_path}",
         "serve", "--host", "127.0.0.1", "--port", str(app_port)],
        cwd=str(workdir), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))
        print(("  PASS  " if ok else "  FAIL  ") + name + (f"  [{detail}]" if detail else ""))

    browser = None
    try:
        wait_for(f"{origin}/login.html")
        user_id = f"resume-{secrets.token_hex(4)}"
        password = secrets.token_urlsafe(16)
        with sync_playwright() as playwright:
            launch_kwargs: dict = {"headless": True}
            executable = os.environ.get("MOMENTUM_E2E_CHROMIUM")
            if executable:
                launch_kwargs["executable_path"] = executable
            if os.name != "nt":
                launch_kwargs["args"] = ["--no-sandbox"]
            browser = playwright.chromium.launch(**launch_kwargs)
            context = browser.new_context(viewport={"width": 1365, "height": 1000}, service_workers="allow")
            page = context.new_page()

            page.goto(f"{origin}/login.html", wait_until="domcontentloaded")
            page.locator("#switchLink").click()
            page.locator("#userId").fill(user_id)
            page.locator("#displayName").fill("Resume E2E")
            page.locator("#password").fill(password)
            page.locator("#submitBtn").click()
            page.wait_for_function("() => document.querySelector('#error')?.textContent?.includes('注册成功')", timeout=15_000)
            page.locator("#password").fill(password)
            page.locator("#submitBtn").click()
            page.wait_for_url("**/app", timeout=15_000)
            if page.locator("#onboardingOverlay").is_visible():
                page.locator("#onboardingSkip").click()

            page.locator("#chatInput").fill("建一个任务，然后慢慢回答")
            page.locator("#chatForm button[type=submit]").click()
            page.wait_for_selector("#chatCancelButton:not([hidden])", timeout=20_000)

            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and task_count(db_path, task_title) == 0:
                time.sleep(0.1)
            check("工具副作用已落库", task_count(db_path, task_title) == 1)

            page.wait_for_function(
                "() => { const el = document.querySelector('#chatLog .message.agent:last-of-type');"
                " return el && el.textContent.trim().length > 0 && !el.textContent.includes('…'); }",
                timeout=20_000,
            )
            partial = page.locator("#chatLog .message.agent").last.inner_text()
            check("中断前已有部分输出", len(partial) > 0, partial[:40])
            run_id = page.evaluate("() => localStorage.getItem('momentum_active_chat_run')")
            check("浏览器记录了运行编号", bool(run_id), str(run_id))

            token = page.evaluate("() => localStorage.getItem('momentum_token')")
            page.close()
            status, payload = 0, {}
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                status, payload = get_run(origin, token, run_id)
                run_payload = payload.get("run", {}) if isinstance(payload, dict) else {}
                if status == 200 and run_payload.get("status") == "interrupted" and run_payload.get("resumable"):
                    break
                time.sleep(0.15)
            check(
                "服务端保存可恢复 RunState",
                status == 200 and payload.get("run", {}).get("status") == "interrupted" and bool(payload.get("run", {}).get("resumable")),
                str(payload.get("run", {}).get("status") if isinstance(payload, dict) else status),
            )

            page = context.new_page()
            page.goto(f"{origin}/app", wait_until="domcontentloaded")
            page.wait_for_selector("#chatLog .resume-chat-button", timeout=15_000)
            if page.locator("#onboardingOverlay").is_visible():
                page.locator("#onboardingSkip").click()
            recovery_text = page.locator("#chatLog .message.agent.resumable-run").inner_text()
            check("关闭标签页后出现继续入口", page.locator("#chatLog .resume-chat-button").is_visible())
            check("恢复气泡保留已有输出", "正在生成一段很长的回答" in recovery_text, recovery_text[:50])
            check("恢复前任务仍只建一次", task_count(db_path, task_title) == 1)

            page.locator("#chatLog .resume-chat-button").click()
            page.wait_for_function(
                "() => document.querySelector('#chatLog .message.agent.resumable-run')?.textContent?.includes('继续后的最终回答')",
                timeout=20_000,
            )
            page.wait_for_function(
                "() => !document.querySelector('#chatLog .resume-chat-button')",
                timeout=15_000,
            )
            check("继续后回答完整显示", "继续后的最终回答" in page.locator("#chatLog .message.agent").last.inner_text())
            check("继续后输入框恢复", page.locator("#chatInput").is_enabled())
            check("继续后任务副作用仍只发生一次", task_count(db_path, task_title) == 1)
            resume_request = stub.requests[-1] if stub.requests else {}
            check(
                "恢复请求携带此前工具结果",
                any(
                    isinstance(message, dict) and message.get("role") == "tool"
                    for message in resume_request.get("messages", [])
                ),
            )

            status, payload = get_run(origin, token, run_id)
            check(
                "运行最终标记为 completed",
                status == 200 and payload.get("run", {}).get("status") == "completed",
                json.dumps(payload, ensure_ascii=False)[:120],
            )
            context.close()
            browser.close()
            browser = None

        diagnostics = {"checks": [{"name": n, "ok": o, "detail": d} for n, o, d in checks]}
        print("DIAGNOSTICS " + json.dumps(diagnostics, ensure_ascii=False))
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        stub.shutdown()
        stub.server_close()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
        shutil.rmtree(workdir, ignore_errors=True)

    passed = sum(1 for _n, ok, _d in checks if ok)
    print("")
    print("================ 结果 ================")
    print(f"通过 {passed}/{len(checks)}")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
