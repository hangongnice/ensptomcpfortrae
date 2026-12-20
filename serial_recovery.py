"""Recognize serial CLI states without sending probes or writing device text to logs."""
import re
from uuid import uuid4

from vendors import clean_cli_output, has_prompt_bytes

# Require the interaction marker at the end. Do not confuse a question in a
# command transcript with an unanswered question at the live prompt.
_QUESTION = re.compile(
    r'(?:[\[(]\s*(?:y(?:es)?\s*[/|,]\s*n(?:o)?|n(?:o)?\s*[/|,]\s*y(?:es)?|confirm|确认)\s*[\])]'
    r'|(?:^|[\s?:：？])(?:yes/no|y/n|n/y)'
    r'|(?:are you sure[^\n]{0,100}|(?:continue|proceed)(?: anyway)?|是否(?:继续|确认)[^\n]{0,72})[?？])'
    r'(?:\s*(?:\[|\()?(?:default\s*[:=]?\s*)?(?:yes|no|y|n)(?:\]|\))?)?'
    r'\s*[:：?？.>]*\s*\Z', re.I)
_AUTH = re.compile(r'(?:password|passcode|username|login|口令|密码|用户名)\s*[:：]\s*\Z', re.I)
_VENDOR = re.compile(
    r'(?:^\s*Ruijie(?:\(config[^)\r\n]*\))?[>#]\s*$|^\s*(?:Ruijie\s+(?:Networks?|Operating|OS|RG-)|RGOS\b)'
    r'|^\s*(?:System (?:description|software version|product name)|Software version|Device type|Product name)'
    r'\s*[:：]\s*[^\n]{0,90}\b(?:Ruijie|RGOS|RG-(?:S\d{4}|RSR\d{2}))'
    r'|^\s*(?:Ruijie\s+)?RG-(?:S\d{4}|RSR\d{2})[\w.-]*\b'
    r'|\bRGOS\s+(?:software|version|\d+\.)|锐捷网络)', re.I | re.M)
_INTERFACE = re.compile(r'^[\w./:-]{1,64}\(config-if-(?:\w*Ethernet|AggregatePort|Vlan)[ \t]+\d[\d./:]*\)#\s*$', re.I | re.M)


def ruijie_evidence(text):
    cleaned = clean_cli_output(text[-32768:])
    if re.search(r'\b(?:Cisco IOS|NX-OS|Comware|Huawei VRP)\b', cleaned, re.I):
        return False
    return bool(_VENDOR.search(cleaned) or _INTERFACE.search(cleaned))


def question_kind(text):
    last = clean_cli_output(text[-1024:]).rstrip().rsplit('\n', 1)[-1]
    if _AUTH.search(last):
        return 'authentication'
    if _QUESTION.search(last):
        return 'confirmation'
    return None


# Whitelist grammar, not values. Never log arbitrary tokens even when the
# echo includes a username, a banner, an address or a command containing keys.
_COMMAND = re.compile(
    r'^(?:show (?:version|running-config|ip ospf|ip route|interfaces?|vlan|spanning-tree)'
    r'|router ospf|router-id|network|passive-interface|interface(?: range)?|ip address'
    r'|ip routing|ip helper-address|ip dhcp pool|port-group|switchport|no shutdown'
    r'|spanning-tree|hostname|vlan|service dhcp|configure terminal|end|exit|write memory|enable)\b', re.I)


def step_details(cmd, stage='command', index=0, total=1):
    match = _COMMAND.match(cmd.strip())
    return dict(stage=stage, step=index + 1 if stage == 'command' else None,
                total=total, family=match[0].lower() if match else 'other')


def safe_tail(text):
    """A structural excerpt only. No raw device output or arguments."""
    tail = clean_cli_output(text[-1024:]).strip()
    if not tail:
        return '[empty]'
    kind = question_kind(tail)
    if kind == 'authentication':
        return '[login prompt]'
    if kind == 'confirmation':
        token = re.search(r'\b(?:yes/no|y/n|n/y|confirm)\b', tail.split('\n')[-1], re.I)
        return '[redacted] [' + (token[0].lower() if token else 'confirmation') + ']'
    if re.search(r'--\s*more\s*--', text[-120:], re.I):
        return '[pager]'
    if re.search(r'\(config[-\w./ ]*\)#\s*$', tail):
        return '[device](config...)#'
    if tail.endswith(('#', '>', ':', '?', '？')):
        return '[redacted] ' + tail[-1]
    return '[redacted]'


def pause_info(reason, text, details):
    return dict(details, id=uuid4().hex, reason=reason, ready=False, tail=safe_tail(text))


def pause_message(info):
    label = {'connect': '建立连接', 'enter': '进入配置', 'exit': '退出配置', 'snapshot': '读取快照'}
    at = label.get(info['stage']) or f"第 {info['step']}/{info['total']} 条"
    if info['family'] != 'other':
        at += f"（{info['family']}）"
    what = {'confirmation': '设备等待确认', 'authentication': '设备等待登录',
            'deadline': '等待提示符超时'}.get(info['reason'], '结果未确认')
    return f'{at} · {what}。串口已保留，请在真交互终端核对。后续命令未发送，勿重发。'


def at_cli(vendor, tail):
    if question_kind(tail):
        return False
    return has_prompt_bytes(vendor, tail.encode('utf-8', errors='replace'))

