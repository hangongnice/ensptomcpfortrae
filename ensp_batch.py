#!/usr/bin/env python3
"""批量 eNSP MCP 客户端 —— 一次握手，按顺序对多台设备执行多条命令。

用法:
    python ensp_batch.py <tasks.json>
tasks.json 形如:
    [ {"path":"127.0.0.1:2000", "command":"display version", "timeout":10}, ... ]
输出: 每步的 path/command/output 紧凑打印到 stdout。
"""
import os, subprocess, json, sys, time, threading, queue

_BASE = os.path.dirname(os.path.abspath(__file__))
PY = next((path for path in (
    os.path.join(_BASE, "runtime", "python.exe"),
    os.path.join(_BASE, "venv", "Scripts", "python.exe"),
) if os.path.isfile(path)), sys.executable)
SCRIPT = os.path.join(_BASE, "mcp_server.py")


class McpClient:
    def __init__(self):
        self.proc = subprocess.Popen(
            [PY, "-B", "-X", "utf8", "-u", SCRIPT],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", bufsize=1,
        )
        # stdout 用后台线程搬运到队列：readline 会无限阻塞，
        # 外层的时间检查永远轮不到（Windows 下 select 也不能用于管道），超时形同虚设
        self._lines = queue.Queue()
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        self._send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "ensp-batch", "version": "1.0"}}})
        self._read()
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._msg_id = 2

    def _pump_stdout(self):
        for line in self.proc.stdout:
            self._lines.put(line)
        self._lines.put(None)  # EOF 标记

    def _send(self, obj):
        self.proc.stdin.write(json.dumps(obj) + "\n")
        self.proc.stdin.flush()

    def _read(self, timeout=90):
        start = time.time()
        while time.time() - start < timeout:
            try:
                line = self._lines.get(timeout=1)
            except queue.Empty:
                continue
            if line is None:
                raise RuntimeError("stdout closed: " + (self.proc.stderr.read() or ""))
            line = line.strip()
            if not line:
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
        raise RuntimeError("timeout")

    def call(self, name, args, timeout=60):
        self._msg_id += 1
        self._send({"jsonrpc": "2.0", "id": self._msg_id, "method": "tools/call",
                    "params": {"name": name, "arguments": args}})
        return self._read(timeout)

    def close(self):
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        self.proc.terminate()


def _extract_output(resp):
    """MCP JSON-RPC 响应 → 可读输出文本。

    mcp_server 对成功响应直接返回纯文本（非 JSON），需兼容三种形态：
    JSON-RPC error、content 内嵌 JSON、content 纯文本。
    """
    if "error" in resp:
        return f"错误: {resp['error']}"
    try:
        text = resp["result"]["content"][0]["text"]
    except (KeyError, IndexError, TypeError):
        return json.dumps(resp, ensure_ascii=False)
    try:
        inner = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text
    if isinstance(inner, dict):
        if "output" in inner:
            return inner["output"]
        if "error" in inner:
            return f"错误: {inner['error']}"
    return json.dumps(inner, ensure_ascii=False, indent=2)


def main():
    with open(sys.argv[1], encoding="utf-8") as f:
        tasks = json.load(f)
    c = McpClient()
    try:
        for i, t in enumerate(tasks):
            path = t["path"]
            tool = t.get("tool", "send_command")
            if tool == "save_device_config":
                args = {"path": path, "timeout": t.get("timeout", 30)}
                cmd = "save"
            else:
                cmd = t["command"]
                args = {"path": path, "command": cmd, "timeout": t.get("timeout", 15)}
            resp = c.call(tool, args)
            out = _extract_output(resp)
            print(f"\n===== [{i}] {path} > {cmd} =====")
            print(out.strip())
    finally:
        c.close()


if __name__ == "__main__":
    main()
