import asyncio
import json
import os
import sys
import time
import ipaddress
from contextlib import asynccontextmanager

# Windows 下管道 stdio 的默认编码跟随系统 locale（GBK），而 MCP stdio 协议要求 UTF-8：
# 含中文的响应（设备回显、错误信息）会被写成 GBK 字节流，导致 MCP 客户端解析失败/断连。
# mcp sdk 的 stdio_server 直接使用 sys.stdout 文本层，故必须在运行前原地重配编码。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8')
    except Exception:
        pass

import httpx
from mcp.server import Server
from mcp.types import Resource, ResourceTemplate, TextContent, Tool
from mcp.server.stdio import stdio_server

from logsetup import setup_logging

MCP_SERVER_NAME = "ensp-mcp-server"
SERVER_URL = os.environ.get("ENSP_SERVER_URL", "http://127.0.0.1:5000")
TOKEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', '.access-token')


class LocalAuthError(RuntimeError):
    pass


class LocalTokenAuth(httpx.Auth):
    def auth_flow(self, request):
        host = request.url.host
        try:
            local = host == 'localhost' or ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = False
        if not local:
            raise LocalAuthError('MCP 只允许连接本机服务')
        try:
            with open(TOKEN_FILE, encoding='ascii') as token_file:
                request.headers['X-ENSP-Token'] = token_file.read().strip()
        except OSError as e:
            raise LocalAuthError('无法读取本地访问令牌，请先启动主服务') from e
        yield request

log = setup_logging('ensp.mcp', 'mcp.log')

mcp_server = Server(MCP_SERVER_NAME)
_http_client: httpx.AsyncClient | None = None
_client_lock = asyncio.Lock()

# --- static tool definitions ---
SOURCE_ARG = {"type": "string", "enum": ["classic", "pro"], "default": "classic"}

_ANNO_READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
_ANNO_LOCAL_WRITE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
_ANNO_SESSION = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
_ANNO_PROPOSE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}
_ANNO_EXEC = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False}

_TOOL_ANNOTATIONS = {
    "scan_devices": _ANNO_READ,
    "list_devices": _ANNO_READ,
    "get_connected_devices": _ANNO_READ,
    "get_topology": _ANNO_READ,
    "list_config_snapshots": _ANNO_READ,
    "diff_config_snapshots": _ANNO_READ,
    "inspect_network": _ANNO_READ,
    "get_network_atlas": _ANNO_READ,
    "query_device_config_section": _ANNO_READ,
    "get_change_plan_status": _ANNO_READ,
    "connect_device": _ANNO_SESSION,
    "disconnect_device": _ANNO_SESSION,
    "connect_all": _ANNO_SESSION,
    "disconnect_all": _ANNO_SESSION,
    "send_break": _ANNO_SESSION,
    "save_device_config": _ANNO_LOCAL_WRITE,
    "rename_device": _ANNO_LOCAL_WRITE,
    "save_topology": _ANNO_LOCAL_WRITE,
    "capture_config_snapshot": _ANNO_LOCAL_WRITE,
    "discover_topology": _ANNO_LOCAL_WRITE,
    "build_network_atlas": _ANNO_LOCAL_WRITE,
    "propose_change_plan": _ANNO_PROPOSE,
    "send_command": _ANNO_EXEC,
    "send_commands": _ANNO_EXEC,
    "send_config": _ANNO_EXEC,
    "send_interactive": _ANNO_EXEC,
    "batch_execute": _ANNO_EXEC,
}

TOOLS = [
    Tool(
        name="scan_devices",
        description="Discover Classic console ports (default) or refresh the configured Pro sandbox with source=pro.",
        inputSchema={
            "type": "object",
            "properties": {
                "source": SOURCE_ARG,
                "start": {"type": "integer", "description": "Start port (default 2000)", "default": 2000},
                "end": {"type": "integer", "description": "End port (default 2050)", "default": 2050},
            },
        },
    ),
    Tool(
        name="connect_device",
        description="Connect using the path from list_devices, or a legacy eNSP localhost port.",
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Stable path returned by list_devices"},
                "port": {"type": "integer", "description": "Legacy eNSP localhost port"},
            },
            "oneOf": [{"required": ["path"]}, {"required": ["port"]}],
        },
    ),
    Tool(
        name="list_devices",
        description="List discovered eNSP devices and registered SSH, Telnet and console devices, including offline devices. Use the returned path for all operations.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="send_command",
        description="Send a single command to a connected device. Returns the command output with an error marker if the device rejected the command. For multiple commands prefer send_commands.",
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Device path (e.g. 127.0.0.1:2000)"},
                "command": {"type": "string", "description": "Command to send (e.g. 'display ip interface brief')"},
                "timeout": {"type": "integer", "description": "Max wait time in seconds (default 15)", "default": 15},
            },
            "required": ["path", "command"],
        },
    ),
    Tool(
        name="send_commands",
        description="Send multiple commands sequentially to a connected eNSP device in one call. "
                    "Each command's output is checked against VRP error patterns (Error: / %Unrecognized / %Incomplete / %Wrong parameter); "
                    "execution stops at the first failing command by default. Much faster than repeated send_command calls.",
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Device path (e.g. 127.0.0.1:2000)"},
                "commands": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Commands to execute in order (user-view commands, no system-view wrapper)",
                },
                "timeout": {"type": "integer", "description": "Max wait per command in seconds (default 10)", "default": 10},
                "stop_on_error": {"type": "boolean", "description": "Stop at the first command error (default true)", "default": True},
            },
            "required": ["path", "commands"],
        },
    ),
    Tool(
        name="send_config",
        description="Apply configuration body only. For Ruijie RGOS and Cisco IOS start at privileged #, "
                    "omit enable/configure terminal/end and retain submode exits. VRP/Comware omit system-view/return. "
                    "On OUTCOME_UNKNOWN stop. If the session is retained, wait for manual resolution in the workbench. Never retry, disconnect or auto-answer a pending prompt.",
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Device path (e.g. 127.0.0.1:2000)"},
                "commands": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Body only, without enable/configure terminal/end or system-view/return (e.g. ['interface GigabitEthernet0/0/1', 'ip address 10.1.1.1 24'])",
                },
                "timeout": {"type": "integer", "description": "Max wait per command in seconds (default 10)", "default": 10},
            },
            "required": ["path", "commands"],
        },
    ),
    Tool(
        name="send_break",
        description="Send Ctrl+C (break) to interrupt a running command on the device",
        inputSchema={
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Device path (e.g. 127.0.0.1:2000)"}},
            "required": ["path"],
        },
    ),
    Tool(
        name="disconnect_device",
        description="Disconnect from an eNSP device",
        inputSchema={
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Device path (e.g. 127.0.0.1:2000)"}},
            "required": ["path"],
        },
    ),
    Tool(
        name="get_connected_devices",
        description="Get list of all connected eNSP devices",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="rename_device",
        description="Rename an eNSP device for easier identification",
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Device path"},
                "name": {"type": "string", "description": "New device name"},
            },
            "required": ["path", "name"],
        },
    ),
    Tool(
        name="get_topology",
        description="Read Classic topology (default) or the current Pro sandbox (source=pro). "
                    "Returns structured data: devices (name/model/port, where port maps to the Telnet path 127.0.0.1:port) "
                    "and links (device-to-device connections). Use it to understand the network layout before configuring devices.",
        inputSchema={"type": "object", "properties": {"source": SOURCE_ARG}},
    ),
    Tool(
        name="save_topology",
        description="Save or update topology data via MCP",
        inputSchema={
            "type": "object",
            "properties": {"data": {"type": "object", "description": "Topology data object to save"}},
        },
    ),
    Tool(
        name="send_interactive",
        description="Send an interactive command that prompts for confirmations (e.g. reboot, "
                    "reset saved-configuration) and answer the prompts automatically. "
                    "interactions is an ordered list of {trigger, response} objects: when the trigger "
                    "substring appears in the output, the response is sent (empty response = press Enter). "
                    "Example: command='reboot', interactions=[{'trigger': 'Are you sure to continue', 'response': 'Y'}]. "
                    "For plain non-interactive commands prefer send_command/send_commands; "
                    "saving config is covered by save_device_config.",
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Device path (e.g. 127.0.0.1:2000)"},
                "command": {"type": "string", "description": "Interactive command to send (e.g. 'reboot')"},
                "interactions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "trigger": {"type": "string", "description": "Substring that identifies the prompt"},
                            "response": {"type": "string", "description": "Text to send when triggered (empty = press Enter)"},
                        },
                        "required": ["trigger", "response"],
                    },
                    "description": "Ordered prompt/response pairs, answered in order (max 20)",
                },
                "timeout": {"type": "integer", "description": "Max wait time in seconds (default 30)", "default": 30},
            },
            "required": ["path", "command", "interactions"],
        },
    ),
    Tool(
        name="save_device_config",
        description="Save device configuration on a Huawei eNSP device. Automatically handles Y/N confirmations, filename prompts, and overwrite prompts.",
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Device path (e.g. 127.0.0.1:2000)"},
                "timeout": {"type": "integer", "description": "Max wait time in seconds (default 30)", "default": 30},
            },
            "required": ["path"],
        },
    ),
    Tool(
        name="connect_all",
        description="Connect discovered devices of the selected source only. Run scan_devices first.",
        inputSchema={"type": "object", "properties": {"source": SOURCE_ARG}},
    ),
    Tool(
        name="disconnect_all",
        description="Disconnect devices of the selected source only.",
        inputSchema={"type": "object", "properties": {"source": SOURCE_ARG}},
    ),
    Tool(
        name="capture_config_snapshot",
        description="Capture and store a running-configuration snapshot for a connected device (e.g. before making major changes).",
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Device path (e.g. 127.0.0.1:2000)"},
                "label": {"type": "string", "description": "Optional note/label for this snapshot (max 80 chars)"},
                "timeout": {"type": "integer", "description": "Max wait time in seconds (default 30)", "default": 30},
            },
            "required": ["path"],
        },
    ),
    Tool(
        name="list_config_snapshots",
        description="List stored configuration snapshots, optionally filtered by device path.",
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Optional device path filter"},
            },
        },
    ),
    Tool(
        name="diff_config_snapshots",
        description="Compare two stored configuration snapshots and return a unified diff with added/removed line stats.",
        inputSchema={
            "type": "object",
            "properties": {
                "left_id": {"type": "string", "description": "Baseline snapshot ID"},
                "right_id": {"type": "string", "description": "Target snapshot ID to compare against baseline"},
            },
            "required": ["left_id", "right_id"],
        },
    ),
    Tool(
        name="inspect_network",
        description="Collect live operational telemetry (interfaces, IPs, UP/DOWN states, LLDP/CDP neighbors, OSPF peers) across connected multi-vendor devices.",
        inputSchema={
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of device paths to inspect (defaults to all connected devices)",
                },
                "timeout": {"type": "integer", "description": "Per-command timeout in seconds (default 12)", "default": 12},
            },
        },
    ),
    Tool(
        name="discover_topology",
        description="Auto-discover live network topology using LLDP/CDP neighbors and interface IPs across all connected devices (Huawei/Cisco/H3C/Ruijie) and persist it to the workbench canvas.",
        inputSchema={
            "type": "object",
            "properties": {
                "timeout": {"type": "integer", "description": "Per-command timeout in seconds (default 12)", "default": 12},
            },
        },
    ),
    Tool(
        name="batch_execute",
        description="Execute commands or configuration lines across multiple connected devices in parallel, with optional multi-vendor auto-save.",
        inputSchema={
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Target device paths (max 50)",
                },
                "mode": {
                    "type": "string",
                    "enum": ["commands", "config"],
                    "description": "Execution mode: 'commands' (exec/user view) or 'config' (vendor config wrapper)",
                    "default": "commands",
                },
                "commands": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Commands to execute on every target device",
                },
                "timeout": {"type": "integer", "description": "Per-command timeout in seconds (default 10)", "default": 10},
                "stop_on_error": {"type": "boolean", "description": "Stop on first command error per device (default true)", "default": True},
                "auto_save": {"type": "boolean", "description": "Automatically save configuration after successful execution", "default": False},
            },
            "required": ["paths", "commands"],
        },
    ),
    Tool(
        name="build_network_atlas",
        description="Concurrently inspect all connected multi-vendor datacenter devices (Huawei/Cisco/H3C/Ruijie) to build a structured Network Atlas covering L2 (VLAN/Trunk/STP), L3 (IP/VRRP), Routing (OSPF/BGP/Static), Security (ACL/NAT/Zones), physical LLDP/CDP topology, and automated health anomalies. Runs silently without flooding terminal buffers. Read-only safe.",
        inputSchema={
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional subset of connected device paths (defaults to all connected devices)",
                },
                "scopes": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["basic", "l2", "routing", "security"]},
                    "description": "Optional dimensions to collect (defaults to all: basic, l2, routing, security)",
                },
                "timeout": {"type": "integer", "description": "Per-command timeout in seconds (default 12)", "default": 12},
            },
        },
    ),
    Tool(
        name="get_network_atlas",
        description="Retrieve the latest persisted Network Atlas report (or a specific section to save context tokens: 'summary', 'markdown', 'anomalies', 'devices', 'topology', 'all').",
        inputSchema={
            "type": "object",
            "properties": {
                "section": {
                    "type": "string",
                    "enum": ["summary", "markdown", "anomalies", "devices", "topology", "all"],
                    "description": "Section to fetch (default 'markdown' for concise full overview)",
                    "default": "markdown",
                },
            },
        },
    ),
    Tool(
        name="query_device_config_section",
        description="Extract only matching configuration blocks (e.g., 'interface GigabitEthernet0/0/1', 'ospf', 'bgp', 'acl', 'vlan 30') from a device's running config or latest snapshot without blowing context limits.",
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Target device path"},
                "query": {"type": "string", "description": "Block keyword or regex (e.g. 'ospf', 'interface GE0/0/0', 'acl 3000')"},
                "max_lines": {"type": "integer", "description": "Maximum lines to return (default 160)", "default": 160},
                "refresh": {"type": "boolean", "description": "Force capturing a fresh running config instead of reusing latest snapshot", "default": False},
            },
            "required": ["path", "query"],
        },
    ),
    Tool(
        name="propose_change_plan",
        description="Submit a structured, multi-stage datacenter Change Plan. By default it remains a draft until human approval in the Web UI. If the Web approval mode is 'full_auto', submission immediately starts background execution of every stage without human approval. Each stage contains per-device tasks with pre_checks assertions, incremental config/commands, reverse rollback_commands, and post_checks verification assertions.",
        inputSchema={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short clear title of this change plan"},
                "summary": {"type": "string", "description": "Architecture rationale and expected impact"},
                "risk_level": {"type": "string", "enum": ["low", "medium", "high"], "default": "medium"},
                "pause_between_stages": {"type": "boolean", "description": "Pause between stages for manual confirmation in manual approval mode; ignored in full_auto mode", "default": True},
                "stages": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "tasks": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "path": {"type": "string"},
                                        "mode": {"type": "string", "enum": ["config", "commands"], "default": "config"},
                                        "commands": {"type": "array", "items": {"type": "string"}},
                                        "rollback_commands": {"type": "array", "items": {"type": "string"}},
                                        "pre_checks": {"type": "array", "items": {"type": "object"}},
                                        "post_checks": {"type": "array", "items": {"type": "object"}},
                                        "auto_save": {"type": "boolean", "default": False},
                                    },
                                    "required": ["path", "commands"],
                                },
                            },
                        },
                        "required": ["name", "tasks"],
                    },
                },
            },
            "required": ["title", "stages"],
        },
    ),
    Tool(
        name="get_change_plan_status",
        description="Inspect the approval state, per-stage execution progress, pre/post assertion results, and baseline/post snapshot IDs for a proposed Change Plan (or list all plans if plan_id is omitted).",
        inputSchema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "string", "description": "Optional change plan ID"},
            },
        },
    ),
]

for _tool in TOOLS:
    _anno = _TOOL_ANNOTATIONS.get(_tool.name)
    if _anno is not None:
        _tool.annotations = dict(_anno)

RESOURCES = [
    Resource(
        uri="ensp://inventory",
        name="Device Inventory",
        description="Unified list of Classic, Pro, SSH, Telnet, and Serial devices with live connection status.",
        mimeType="application/json",
    ),
    Resource(
        uri="ensp://topology/classic",
        name="Classic & Discovered Topology",
        description="Current Classic or LLDP/CDP discovered topology graph (devices, coordinates, links).",
        mimeType="application/json",
    ),
    Resource(
        uri="ensp://topology/pro",
        name="eNSP Pro Sandbox Topology",
        description="Live node and link topology of the active eNSP Pro sandbox.",
        mimeType="application/json",
    ),
    Resource(
        uri="ensp://atlas/latest",
        name="Latest Datacenter Network Atlas (Markdown)",
        description="Latest persisted datacenter architecture brief covering interfaces, routing, L2, security, and anomalies.",
        mimeType="text/markdown",
    ),
    Resource(
        uri="ensp://atlas/anomalies",
        name="Latest Network Atlas Anomalies",
        description="Automated operational risk and misconfiguration findings from the latest Network Atlas.",
        mimeType="application/json",
    ),
    Resource(
        uri="ensp://snapshots",
        name="Configuration Snapshots Index",
        description="Metadata index of stored device running-configuration snapshots.",
        mimeType="application/json",
    ),
    Resource(
        uri="ensp://change-plans",
        name="Change Plans Index",
        description="List of proposed and executed multi-stage change plans with approval and stage status.",
        mimeType="application/json",
    ),
]

RESOURCE_TEMPLATES = [
    ResourceTemplate(
        uriTemplate="ensp://snapshots/{snapshot_id}",
        name="Configuration Snapshot Content",
        description="Full cleaned running-configuration text of a stored snapshot by ID.",
        mimeType="text/plain",
    ),
    ResourceTemplate(
        uriTemplate="ensp://change-plans/{plan_id}",
        name="Change Plan Detail",
        description="Full structured JSON of a specific multi-stage change plan by ID.",
        mimeType="application/json",
    ),
]


async def _get_client() -> httpx.AsyncClient:
    global _http_client
    async with _client_lock:
        if _http_client is None:
            _http_client = httpx.AsyncClient(
                timeout=60.0,  # 快操作（查询/连接/断开）的默认超时
                limits=httpx.Limits(max_keepalive_connections=5),
                auth=LocalTokenAuth(),
                headers={"X-ENSP-Source": "MCP"},
            )
        return _http_client


def _req_timeout(*cmd_seconds, overhead: float = 10.0, floor: float = 60.0) -> httpx.Timeout:
    """按命令执行时长推导 HTTP 请求超时，保证 MCP 层不会比设备命令先超时。

    app 层 timeout 上限 300s，此处天然对齐：命令越长请求窗口越大。
    """
    total = sum(cmd_seconds) if cmd_seconds else 0
    return httpx.Timeout(max(floor, total + overhead))


async def _close_client():
    global _http_client
    async with _client_lock:
        if _http_client is not None:
            await _http_client.aclose()
            _http_client = None


# --- dispatch table for tool handlers ---
def _format_device_list(devices):
    """把设备清单渲染成一行一台的列表，而不是让 AI 啃原始 JSON。"""
    if not devices:
        return '未发现任何设备'
    lines = [f'共 {len(devices)} 台设备：']
    for d in devices:
        if isinstance(d, dict):
            port = d.get('port') if d.get('port') is not None else d.get('path', '?')
            name = d.get('name') or d.get('path', '?')
            ready = '' if 'ready' not in d else (' 已就绪' if d['ready'] else ' 未就绪')
            detail = ''
            if d.get('transport') == 'serial':
                detail = f" · {d.get('serial_port', '')} · {d.get('vendor', 'generic')}"
                if d.get('serial_pause'):
                    detail += ' · 已暂停，等待人工处理'
            lines.append(f'  {port:<6} {name}{ready}{detail}')
        else:
            lines.append(f'  {d}')
    return '\n'.join(lines)


def _tool_text(resp):
    """把主服务器 HTTP 响应解析成给 AI 的简洁文本，避免让 AI 啃原始 JSON。"""
    try:
        data = resp.json()
    except Exception:
        return resp.text
    if not isinstance(data, dict):
        if isinstance(data, list):
            return _format_device_list(data)
        return json.dumps(data, ensure_ascii=False, indent=2)
    if data.get('success') is False:
        text = f"错误: {data.get('error', '未知错误')}"
        if data.get('code'):
            text += f" ({data['code']})"
        if data.get('connection_retained'):
            text += '\n串口会话保留，需人工处理。不要发送应答、重连或重试。'
        if data.get('output'):
            text += '\n部分输出:\n' + data['output']
        if data.get('results'):
            text += '\n已确认结果:\n' + json.dumps(data['results'], ensure_ascii=False)
        return text
    if 'results' in data:
        # 批量/配置结果：逐条格式化，出错条目带醒目标记
        parts = []
        if data.get('reconnected'):
            parts.append('[提示: 连接曾断开，已自动重连并完成剩余命令]')
        if data.get('message'):
            parts.append(data['message'])
        if data.get('error'):
            parts.append(f"错误: {data['error']}")
        for r in data['results']:
            if 'index' not in r and 'command' not in r:
                # 连接/断开类结果：没有 index/command，只有 port/path + success
                target = r.get('port') or r.get('path') or '?'
                line = f"--- 端口 {target}  {'已连接' if r.get('success') else '失败'}"
                if not r.get('success'):
                    line += f"：{r.get('error', '未知原因')}"
                elif r.get('name'):
                    line += f"（{r['name']}）"
                parts.append(line)
                continue
            head = f"--- [{r.get('index', '?')}] {r.get('command', '')}"
            if r.get('command_ok') is False:
                head += f"  <-- 命令出错: {r.get('error_line', '未知原因')}"
            parts.append(head + '\n' + (r.get('output') or r.get('error') or '').strip())
        if data.get('warning'):
            parts.append(f"警告: {data['warning']}")
        if data.get('config_ok') is not None:
            parts.append(f"整体结果: {'配置成功' if data['config_ok'] else '配置未完成'}")
        return '\n'.join(parts)
    if 'output' in data:
        # 输出经 app 层 gbk 解码(errors='replace')后已是合法 str，UTF-8 stdio 通道安全
        text = data['output']
        if data.get('command_ok') is False:
            text = '设备命令出错: ' + str(data.get('error_line', '未知错误')) + '\n' + text
        if data.get('reconnected'):
            text = '[提示: 连接曾断开，已自动重连并重试成功]\n' + text
        return text
    out = {k: v for k, v in data.items() if k != 'success'}
    return json.dumps(out, ensure_ascii=False, indent=2)


class ToolFailure(Exception):
    pass


def _response_content(resp):
    text = _tool_text(resp)
    try:
        data = resp.json()
    except ValueError:
        data = None
    failed = not resp.is_success
    if isinstance(data, dict):
        failed = (failed or data.get('success') is False or data.get('command_ok') is False
                  or data.get('config_ok') is False
                  or any(isinstance(item, dict) and
                         (item.get('command_ok') is False or item.get('success') is False)
                         for item in data.get('results', [])))
    if failed:
        raise ToolFailure(text)
    return [TextContent(type='text', text=text)]


async def _scan_devices(arguments: dict):
    client = await _get_client()
    start = arguments.get("start", 2000)
    end = arguments.get("end", 2050)
    params = {"start": start, "end": end, "source": arguments.get("source", "classic")}
    # 扫描按每端口约 80ms 均摊（20 并发 × 0.5s 连接超时）估算总时长
    resp = await client.get(f"{SERVER_URL}/api/devices/scan", params=params,
                            timeout=_req_timeout((end - start + 1) * 0.08))
    return _response_content(resp)


async def _connect_device(arguments: dict):
    client = await _get_client()
    target = {"path": arguments["path"]} if "path" in arguments else {"port": arguments["port"]}
    resp = await client.post(f"{SERVER_URL}/api/devices/connect", json=target)
    return _response_content(resp)


async def _list_devices(arguments: dict):
    client = await _get_client()
    resp = await client.get(f"{SERVER_URL}/api/inventory")
    if not resp.is_success:
        return _response_content(resp)
    return [TextContent(type='text', text=json.dumps(resp.json(), ensure_ascii=False))]


async def _send_command(arguments: dict):
    client = await _get_client()
    timeout = arguments.get("timeout", 15)
    resp = await client.post(
        f"{SERVER_URL}/api/devices/command",
        json={
            "path": arguments["path"],
            "command": arguments["command"],
            "timeout": timeout,
        },
        timeout=_req_timeout(timeout),
    )
    return _response_content(resp)


async def _send_commands(arguments: dict):
    client = await _get_client()
    commands = arguments.get("commands") or []
    per_timeout = arguments.get("timeout", 10)
    resp = await client.post(
        f"{SERVER_URL}/api/devices/commands",
        json={
            "path": arguments["path"],
            "commands": commands,
            "timeout": per_timeout,
            "stop_on_error": arguments.get("stop_on_error", True),
        },
        timeout=_req_timeout(per_timeout * max(len(commands), 1)),
    )
    return _response_content(resp)


async def _send_config(arguments: dict):
    client = await _get_client()
    commands = arguments.get("commands") or []
    per_timeout = arguments.get("timeout", 10)
    resp = await client.post(
        f"{SERVER_URL}/api/devices/config",
        json={
            "path": arguments["path"],
            "commands": commands,
            "timeout": per_timeout,
        },
        # system-view + N 条配置 + return，按额外 2 条命令时长预留窗口
        timeout=_req_timeout(per_timeout * (max(len(commands), 1) + 2)),
    )
    return _response_content(resp)


async def _send_break(arguments: dict):
    client = await _get_client()
    resp = await client.post(f"{SERVER_URL}/api/devices/break", json={"path": arguments["path"]})
    return _response_content(resp)


async def _disconnect_device(arguments: dict):
    client = await _get_client()
    resp = await client.post(f"{SERVER_URL}/api/devices/disconnect", json={"path": arguments["path"]})
    return _response_content(resp)


async def _get_connected_devices(arguments: dict):
    client = await _get_client()
    resp = await client.get(f"{SERVER_URL}/api/devices")
    return _response_content(resp)


async def _rename_device(arguments: dict):
    client = await _get_client()
    resp = await client.post(
        f"{SERVER_URL}/api/devices/rename",
        json={"path": arguments["path"], "name": arguments["name"]},
    )
    return _response_content(resp)


async def _get_topology(arguments: dict):
    client = await _get_client()
    resp = await client.get(f"{SERVER_URL}/api/topology", params={"source": arguments.get("source", "classic")})
    return _response_content(resp)


async def _save_topology(arguments: dict):
    client = await _get_client()
    resp = await client.post(f"{SERVER_URL}/api/topology", json=arguments.get("data", {}))
    return _response_content(resp)


async def _send_interactive(arguments: dict):
    client = await _get_client()
    timeout = arguments.get("timeout", 30)
    resp = await client.post(
        f"{SERVER_URL}/api/devices/interactive",
        json={
            "path": arguments["path"],
            "command": arguments["command"],
            "interactions": arguments.get("interactions") or [],
            "timeout": timeout,
        },
        timeout=_req_timeout(timeout),
    )
    return _response_content(resp)


async def _save_device_config(arguments: dict):
    client = await _get_client()
    timeout = arguments.get("timeout", 30)
    resp = await client.post(
        f"{SERVER_URL}/api/devices/save",
        json={
            "path": arguments["path"],
            "timeout": timeout,
        },
        timeout=_req_timeout(timeout),
    )
    return _response_content(resp)


async def _connect_all(arguments: dict):
    client = await _get_client()
    # 并行连接多台设备，给足窗口
    resp = await client.post(f"{SERVER_URL}/api/devices/connect_all", params={"source": arguments.get("source", "classic")}, timeout=120.0)
    return _response_content(resp)


async def _disconnect_all(arguments: dict):
    client = await _get_client()
    resp = await client.post(f"{SERVER_URL}/api/devices/disconnect_all", params={"source": arguments.get("source", "classic")})
    return _response_content(resp)


async def _capture_config_snapshot(arguments: dict):
    client = await _get_client()
    timeout = arguments.get("timeout", 30)
    resp = await client.post(
        f"{SERVER_URL}/api/snapshots/capture",
        json={
            "path": arguments["path"],
            "label": arguments.get("label", ""),
            "timeout": timeout,
        },
        timeout=_req_timeout(timeout),
    )
    if not resp.is_success:
        return _response_content(resp)
    data = resp.json()
    if data.get("success") is False:
        return _response_content(resp)
    snap = data.get("snapshot", {})
    note = f"（{snap['label']}）" if snap.get("label") else ""
    text = (f"已保存配置快照: {snap.get('name', snap.get('path'))}{note}\n"
            f"ID: {snap.get('id')} | 行数: {snap.get('line_count')} | 时间: {snap.get('created_at')}")
    return [TextContent(type="text", text=text)]


async def _list_config_snapshots(arguments: dict):
    client = await _get_client()
    params = {"path": arguments["path"]} if arguments.get("path") else None
    resp = await client.get(f"{SERVER_URL}/api/snapshots", params=params)
    if not resp.is_success:
        return _response_content(resp)
    return [TextContent(type="text", text=json.dumps(resp.json(), ensure_ascii=False))]


async def _diff_config_snapshots(arguments: dict):
    client = await _get_client()
    resp = await client.post(
        f"{SERVER_URL}/api/snapshots/diff",
        json={"left_id": arguments["left_id"], "right_id": arguments["right_id"]},
    )
    if not resp.is_success:
        return _response_content(resp)
    data = resp.json()
    if data.get("success") is False:
        return _response_content(resp)
    stats = data.get("stats", {})
    summary = (f"对比结果：+{stats.get('added', 0)} / -{stats.get('removed', 0)} / "
               f"未变 {stats.get('unchanged', 0)} 行"
               + ("（完全一致）" if stats.get("identical") else ""))
    unified = data.get("unified") or ""
    text = summary + ("\n\n" + unified if unified else "")
    return [TextContent(type="text", text=text)]


async def _inspect_network(arguments: dict):
    client = await _get_client()
    timeout = arguments.get("timeout", 12)
    payload = {"timeout": timeout}
    if arguments.get("paths"):
        payload["paths"] = arguments["paths"]
    resp = await client.post(
        f"{SERVER_URL}/api/topology/telemetry",
        json=payload,
        timeout=_req_timeout(timeout * 4, floor=60.0),
    )
    if not resp.is_success:
        return _response_content(resp)
    data = resp.json()
    if isinstance(data, dict) and data.get("success") is False:
        return _response_content(resp)
    return [TextContent(type="text", text=json.dumps(data, ensure_ascii=False))]


async def _discover_topology(arguments: dict):
    client = await _get_client()
    timeout = arguments.get("timeout", 12)
    resp = await client.post(
        f"{SERVER_URL}/api/topology/discover",
        json={"timeout": timeout},
        timeout=_req_timeout(timeout * 4, floor=60.0),
    )
    if not resp.is_success:
        return _response_content(resp)
    data = resp.json()
    if data.get("success") is False:
        return _response_content(resp)
    topo = data.get("topology", {})
    summary = (f"拓扑自动发现完成：共识别 {data.get('discovered_devices', 0)} 台设备、"
               f"{data.get('discovered_links', 0)} 条链路并已保存到画布。\n"
               + json.dumps(topo, ensure_ascii=False))
    return [TextContent(type="text", text=summary)]


async def _batch_execute(arguments: dict):
    client = await _get_client()
    commands = arguments.get("commands") or []
    per_timeout = arguments.get("timeout", 10)
    resp = await client.post(
        f"{SERVER_URL}/api/devices/batch_execute",
        json={
            "paths": arguments["paths"],
            "mode": arguments.get("mode", "commands"),
            "commands": commands,
            "timeout": per_timeout,
            "stop_on_error": arguments.get("stop_on_error", True),
            "auto_save": arguments.get("auto_save", False),
        },
        timeout=_req_timeout(per_timeout * (max(len(commands), 1) + 4), floor=90.0),
    )
    if not resp.is_success:
        return _response_content(resp)
    data = resp.json()
    if isinstance(data, dict):
        if data.get("success") is False:
            return _response_content(resp)
        if data.get("failed", 0) > 0 or data.get("unknown", 0) > 0:
            raise ToolFailure(json.dumps(data, ensure_ascii=False))
    return [TextContent(type="text", text=json.dumps(data, ensure_ascii=False))]


async def _build_network_atlas(arguments: dict):
    client = await _get_client()
    timeout = arguments.get("timeout", 12)
    payload = {"timeout": timeout, "silent": True}
    if arguments.get("paths"):
        payload["paths"] = arguments["paths"]
    if arguments.get("scopes"):
        payload["scopes"] = arguments["scopes"]
    resp = await client.post(
        f"{SERVER_URL}/api/atlas/build",
        json=payload,
        timeout=_req_timeout(timeout * 8, floor=120.0),
    )
    if not resp.is_success:
        return _response_content(resp)
    data = resp.json()
    if data.get("success") is False:
        return _response_content(resp)
    atlas = data.get("atlas", {})
    return [TextContent(type="text", text=atlas.get("markdown") or json.dumps(atlas.get("summary", {}), ensure_ascii=False))]


async def _get_network_atlas(arguments: dict):
    client = await _get_client()
    section = arguments.get("section", "markdown")
    resp = await client.get(f"{SERVER_URL}/api/atlas/latest", params={"section": section})
    if not resp.is_success:
        return _response_content(resp)
    data = resp.json()
    if isinstance(data, dict) and data.get("success") is False:
        return _response_content(resp)
    if section == "markdown" and isinstance(data, dict) and data.get("markdown"):
        return [TextContent(type="text", text=data["markdown"])]
    return [TextContent(type="text", text=json.dumps(data, ensure_ascii=False))]


async def _query_device_config_section(arguments: dict):
    client = await _get_client()
    resp = await client.post(
        f"{SERVER_URL}/api/atlas/config_section",
        json={
            "path": arguments["path"],
            "query": arguments["query"],
            "max_lines": arguments.get("max_lines", 160),
            "refresh": bool(arguments.get("refresh", False)),
        },
        timeout=60.0,
    )
    if not resp.is_success:
        return _response_content(resp)
    data = resp.json()
    if data.get("success") is False:
        return _response_content(resp)
    header = (f"# {data.get('device_name', data.get('path'))} 配置段匹配 [{data.get('query')}] "
              f"(命中 {data.get('matched_blocks', 0)} 块 / {data.get('total_lines', 0)} 行"
              + (" · 已截断" if data.get("truncated") else "") + f" · 来源 {data.get('source')})\n")
    return [TextContent(type="text", text=header + (data.get("content") or "(未匹配到任何配置段)"))]


async def _propose_change_plan(arguments: dict):
    client = await _get_client()
    resp = await client.post(f"{SERVER_URL}/api/change_plans", json=arguments)
    if not resp.is_success:
        return _response_content(resp)
    data = resp.json()
    if data.get("success") is False:
        return _response_content(resp)
    plan = data.get("plan", {})
    stage_count = len(plan.get("stages") or [])
    task_count = sum(len(st.get("tasks") or []) for st in (plan.get("stages") or []))
    automatic = bool(data.get('auto_execution_started'))
    heading = '已提交变更工单并启动全自动后台执行：' if automatic else '已提交变更工单草稿等待人工审批：'
    next_step = (
        f"- 当前状态：{plan.get('status')}\n"
        "无需 Web 人工审批。请使用 get_change_plan_status 查询执行进度；遇到 paused_on_error 时检查断言、设备输出与只读锁，不要重复提交同一变更。"
        if automatic else
        "请在 Web 工作台「变更工单」视图审阅具体命令与回滚脚本，并点击「批准并执行」。"
    )
    text = (
        f"{heading}\n"
        f"- 工单 ID：{plan.get('id')}\n"
        f"- 标题：{plan.get('title')}（风险等级：{plan.get('risk_level')}）\n"
        f"- 结构：{stage_count} 个阶段 / {task_count} 个设备任务\n"
        f"{next_step}"
    )
    return [TextContent(type="text", text=text)]


async def _get_change_plan_status(arguments: dict):
    client = await _get_client()
    plan_id = arguments.get("plan_id")
    url = f"{SERVER_URL}/api/change_plans/{plan_id}" if plan_id else f"{SERVER_URL}/api/change_plans"
    resp = await client.get(url)
    if not resp.is_success:
        return _response_content(resp)
    data = resp.json()
    if isinstance(data, dict) and data.get("success") is False:
        return _response_content(resp)
    return [TextContent(type="text", text=json.dumps(data, ensure_ascii=False))]


_TOOL_HANDLERS = {
    "scan_devices": _scan_devices,
    "list_devices": _list_devices,
    "connect_device": _connect_device,
    "send_command": _send_command,
    "send_commands": _send_commands,
    "send_config": _send_config,
    "send_interactive": _send_interactive,
    "send_break": _send_break,
    "disconnect_device": _disconnect_device,
    "get_connected_devices": _get_connected_devices,
    "rename_device": _rename_device,
    "get_topology": _get_topology,
    "save_topology": _save_topology,
    "save_device_config": _save_device_config,
    "connect_all": _connect_all,
    "disconnect_all": _disconnect_all,
    "capture_config_snapshot": _capture_config_snapshot,
    "list_config_snapshots": _list_config_snapshots,
    "diff_config_snapshots": _diff_config_snapshots,
    "inspect_network": _inspect_network,
    "discover_topology": _discover_topology,
    "batch_execute": _batch_execute,
    "build_network_atlas": _build_network_atlas,
    "get_network_atlas": _get_network_atlas,
    "query_device_config_section": _query_device_config_section,
    "propose_change_plan": _propose_change_plan,
    "get_change_plan_status": _get_change_plan_status,
}


@mcp_server.list_tools()
async def list_tools():
    return TOOLS


@mcp_server.list_resources()
async def list_resources():
    return RESOURCES


@mcp_server.list_resource_templates()
async def list_resource_templates():
    return RESOURCE_TEMPLATES


@mcp_server.read_resource()
async def read_resource(uri) -> str:
    raw_uri = str(uri)
    client = await _get_client()
    if raw_uri == "ensp://inventory":
        resp = await client.get(f"{SERVER_URL}/api/inventory")
        resp.raise_for_status()
        return json.dumps(resp.json(), ensure_ascii=False, indent=2)
    if raw_uri == "ensp://topology/classic":
        resp = await client.get(f"{SERVER_URL}/api/topology", params={"source": "classic"})
        resp.raise_for_status()
        return json.dumps(resp.json(), ensure_ascii=False, indent=2)
    if raw_uri == "ensp://topology/pro":
        resp = await client.get(f"{SERVER_URL}/api/topology", params={"source": "pro"})
        resp.raise_for_status()
        return json.dumps(resp.json(), ensure_ascii=False, indent=2)
    if raw_uri == "ensp://atlas/latest":
        resp = await client.get(f"{SERVER_URL}/api/atlas/latest", params={"section": "markdown"})
        resp.raise_for_status()
        data = resp.json()
        return data.get("markdown") or json.dumps(data, ensure_ascii=False, indent=2)
    if raw_uri == "ensp://atlas/anomalies":
        resp = await client.get(f"{SERVER_URL}/api/atlas/latest", params={"section": "anomalies"})
        resp.raise_for_status()
        return json.dumps(resp.json(), ensure_ascii=False, indent=2)
    if raw_uri == "ensp://snapshots":
        resp = await client.get(f"{SERVER_URL}/api/snapshots")
        resp.raise_for_status()
        return json.dumps(resp.json(), ensure_ascii=False, indent=2)
    if raw_uri.startswith("ensp://snapshots/"):
        snap_id = raw_uri.removeprefix("ensp://snapshots/").strip("/")
        if not snap_id or "/" in snap_id:
            raise ValueError(f"无效的快照资源 URI: {raw_uri}")
        resp = await client.get(f"{SERVER_URL}/api/snapshots/{snap_id}")
        resp.raise_for_status()
        data = resp.json()
        return data.get("content", "")
    if raw_uri == "ensp://change-plans":
        resp = await client.get(f"{SERVER_URL}/api/change_plans")
        resp.raise_for_status()
        return json.dumps(resp.json(), ensure_ascii=False, indent=2)
    if raw_uri.startswith("ensp://change-plans/"):
        plan_id = raw_uri.removeprefix("ensp://change-plans/").strip("/")
        if not plan_id or "/" in plan_id:
            raise ValueError(f"无效的变更工单资源 URI: {raw_uri}")
        resp = await client.get(f"{SERVER_URL}/api/change_plans/{plan_id}")
        resp.raise_for_status()
        return json.dumps(resp.json(), ensure_ascii=False, indent=2)
    raise ValueError(f"未知资源 URI: {raw_uri}")


@mcp_server.call_tool()
async def call_tool(name: str, arguments: dict):
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        raise ToolFailure(f'未知工具: {name}')
    t0 = time.monotonic()
    try:
        result = await handler(arguments)
        log.info("tool %s ok (%.2fs)", name, time.monotonic() - t0)
        return result
    except ToolFailure:
        log.warning('tool %s 返回业务错误 (%.2fs)', name, time.monotonic() - t0)
        raise
    except LocalAuthError as e:
        raise ToolFailure(str(e)) from e
    except httpx.ConnectError as e:
        log.warning("tool %s: 主服务器未启动 (%.2fs)", name, time.monotonic() - t0)
        raise ToolFailure('无法连接主服务器，请确认 app.py 已启动') from e
    except httpx.TimeoutException as e:
        log.warning("tool %s: 请求超时 (%.2fs)", name, time.monotonic() - t0)
        raise ToolFailure('请求超时，命令结果可能未知，请检查设备状态') from e
    except Exception as e:
        log.exception("tool %s 执行失败", name)
        raise ToolFailure('工具执行失败，请查看 MCP 日志') from e


@asynccontextmanager
async def _server_lifespan():
    """Ensure httpx client is closed on shutdown."""
    try:
        yield
    finally:
        await _close_client()


async def run_mcp_server():
    async with _server_lifespan():
        async with stdio_server() as (read_stream, write_stream):
            await mcp_server.run(read_stream, write_stream, mcp_server.create_initialization_options())


if __name__ == "__main__":
    # stdio MCP 的 stdout 是协议通道，日志必须走 stderr
    print("eNSP MCP Server starting...", file=sys.stderr)
    print(f"Connecting to main server at {SERVER_URL}", file=sys.stderr)
    print("Make sure the main server (app.py) is running first!", file=sys.stderr)
    asyncio.run(run_mcp_server())
