"""Unified multi-vendor CLI strategy layer: Huawei VRP, Cisco IOS/IOS-XE, H3C Comware, Ruijie RGOS, Generic."""
from dataclasses import dataclass
import re

VALID_VENDORS = ('vrp', 'ios', 'comware', 'rgos', 'generic')

# ANSI CSI/OSC escape sequences and carriage-return pager wipe artifacts
_ANSI_RE = re.compile(r'\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])')
_PAGER_NOISE_RE = re.compile(r'(?:----\s*More\s*----|--\s*More\s*--)[ \t\x08\r]*', re.IGNORECASE)

# Huawei VRP & H3C Comware prompt patterns (bytes & str)
_PROMPT_CHARS_B = rb'[\w\x80-\xff.~/-]{1,48}'
_NOT_PROMPT_B = rb'(?!(?:V\d+R\d+|Y/N|y/n|yes/no|YES/NO|confirm|Confirm))'
_HRP_PREFIX_B = rb'(?:(?:HRP|hrp)_[MSms])?'
_VRP_PROMPT_BODY_B = rb'(?:<' + _PROMPT_CHARS_B + rb'>|\[' + _NOT_PROMPT_B + _PROMPT_CHARS_B + rb'\])'
VRP_PROMPT_RE_B = re.compile(rb'(?:^|[\r\n])[ \t]*' + _HRP_PREFIX_B + _VRP_PROMPT_BODY_B + rb'[ \t]*$')

# Cisco IOS / Ruijie RGOS / generic shell prompts (bytes & str)
SHELL_PROMPT_RE_B = re.compile(
    rb'(?:^|[\r\n])[ \t]*[\w./:@~-]{1,64}(?:\([\w./-]{1,48}(?:[ \t]+[\w./:-]{1,32}){0,2}\))?[>#\$][ \t]*$'
)

_HRP_PREFIX_S = r'(?:(?:HRP|hrp)_[MSms])?'
_NOT_PROMPT_S = r'(?!(?:V\d+R\d+|Y/N|y/n|yes/no|YES/NO|confirm|Confirm))'
VRP_USER_PROMPT_RE = re.compile(r'(?:^|[\r\n])[ \t]*' + _HRP_PREFIX_S + r'<[\w./-]{1,48}>[ \t]*$')
VRP_CONFIG_PROMPT_RE = re.compile(
    r'(?:^|[\r\n])[ \t]*' + _HRP_PREFIX_S + r'\[' + _NOT_PROMPT_S + r'[\w.~/-]{1,48}\][ \t]*$'
)

IOS_USER_EXEC_RE = re.compile(r'(?:^|[\r\n])[ \t]*[\w./:-]{1,64}>[ \t]*$')
IOS_PRIV_EXEC_RE = re.compile(r'(?:^|[\r\n])[ \t]*[\w./:-]{1,64}#[ \t]*$')
IOS_CONFIG_PROMPT_RE = re.compile(r'(?:^|[\r\n])[ \t]*[\w./:-]{1,64}\([^\r\n()]{1,48}\)#[ \t]*$')

_VRP_ERROR_RE = re.compile(
    r'^[ \t]*(?:Error:[^\r\n]{0,200}'
    r'|%[ \t]*(?:Unrecognized|Incomplete|Wrong|Too many|Ambiguous|Invalid|Unknown)[^\r\n]{0,120})',
    re.MULTILINE,
)

_IOS_ERROR_RE = re.compile(
    r'^[ \t]*(?:%[ \t]*(?:Invalid input detected|Incomplete command|Ambiguous command'
    r'|Unknown command|Unrecognized command|Bad IP address|Error|Cannot|Overlaps|'
    r'[\w-]+ overlaps with)[^\r\n]{0,180}'
    r'|Invalid input detected at[^\r\n]{0,120})',
    re.MULTILINE | re.IGNORECASE,
)


@dataclass(frozen=True)
class VendorProfile:
    key: str
    label: str
    pagers: tuple
    enter_config_cmd: str | None
    exit_config_cmd: str | None
    save_mode: str | None  # 'interactive_vrp' | 'command' | None
    save_cmd: str | None
    running_config_cmd: str
    if_brief_cmd: str
    lldp_cmd: str
    lldp_fallback_cmd: str | None
    route_cmd: str
    ospf_cmd: str
    bgp_cmd: str
    undo_prefix: str  # 'undo' or 'no'


VENDORS: dict[str, VendorProfile] = {
    'vrp': VendorProfile(
        key='vrp',
        label='华为 VRP',
        pagers=(b'---- More ----', b'---- more ----'),
        enter_config_cmd='system-view',
        exit_config_cmd='return',
        save_mode='interactive_vrp',
        save_cmd='save',
        running_config_cmd='display current-configuration',
        if_brief_cmd='display ip interface brief',
        lldp_cmd='display lldp neighbor brief',
        lldp_fallback_cmd=None,
        route_cmd='display ip routing-table',
        ospf_cmd='display ospf peer brief',
        bgp_cmd='display bgp peer',
        undo_prefix='undo',
    ),
    'comware': VendorProfile(
        key='comware',
        label='华三 Comware',
        pagers=(b'---- More ----', b'---- more ----', b'--More--'),
        enter_config_cmd='system-view',
        exit_config_cmd='return',
        save_mode='command',
        save_cmd='save force',
        running_config_cmd='display current-configuration',
        if_brief_cmd='display ip interface brief',
        lldp_cmd='display lldp neighbor-information list',
        lldp_fallback_cmd='display lldp neighbor brief',
        route_cmd='display ip routing-table',
        ospf_cmd='display ospf peer brief',
        bgp_cmd='display bgp peer ipv4',
        undo_prefix='undo',
    ),
    'ios': VendorProfile(
        key='ios',
        label='思科 IOS',
        pagers=(b'--More--', b'-- More --', b'---- More ----'),
        enter_config_cmd='configure terminal',
        exit_config_cmd='end',
        save_mode='command',
        save_cmd='write memory',
        running_config_cmd='show running-config',
        if_brief_cmd='show ip interface brief',
        lldp_cmd='show cdp neighbors detail',
        lldp_fallback_cmd='show lldp neighbors',
        route_cmd='show ip route',
        ospf_cmd='show ip ospf neighbor',
        bgp_cmd='show ip bgp summary',
        undo_prefix='no',
    ),
    'rgos': VendorProfile(
        key='rgos',
        label='锐捷 RGOS',
        pagers=(b'--More--', b'-- More --', b'---- More ----'),
        enter_config_cmd='configure terminal',
        exit_config_cmd='end',
        save_mode='command',
        save_cmd='write memory',
        running_config_cmd='show running-config',
        if_brief_cmd='show ip interface brief',
        lldp_cmd='show lldp neighbors',
        lldp_fallback_cmd='show cdp neighbors detail',
        route_cmd='show ip route',
        ospf_cmd='show ip ospf neighbor',
        bgp_cmd='show ip bgp summary',
        undo_prefix='no',
    ),
    'generic': VendorProfile(
        key='generic',
        label='通用设备',
        pagers=(b'---- More ----', b'--More--'),
        enter_config_cmd=None,
        exit_config_cmd=None,
        save_mode=None,
        save_cmd=None,
        running_config_cmd='show running-config',
        if_brief_cmd='show ip interface brief',
        lldp_cmd='show lldp neighbors',
        lldp_fallback_cmd=None,
        route_cmd='show ip route',
        ospf_cmd='show ip ospf neighbor',
        bgp_cmd='show ip bgp summary',
        undo_prefix='no',
    ),
}


def get_vendor(vendor: str | None) -> VendorProfile:
    return VENDORS.get(vendor or 'vrp', VENDORS['generic'])


def clean_cli_output(text: str) -> str:
    """Strip ANSI escape sequences and resolve pager backspaces for clean AI/archive text."""
    if not text:
        return ''
    cleaned = _ANSI_RE.sub('', text)
    cleaned = _PAGER_NOISE_RE.sub('', cleaned)
    # Apply backspace (\x08) erasures cleanly
    if '\x08' in cleaned:
        out = []
        for ch in cleaned:
            if ch == '\x08':
                if out and out[-1] not in ('\n', '\r'):
                    out.pop()
            else:
                out.append(ch)
        cleaned = ''.join(out)
    cleaned = cleaned.replace('\r\n', '\n').replace('\r', '\n')
    # Collapse trailing horizontal spaces left by pager clearing lines
    cleaned = re.sub(r'[ \t]+\n', '\n', cleaned)
    return cleaned


# RGOS can print a link/STP event just after the prompt. Only discard complete
# syslog records with a severity and mnemonic. Never search arbitrary history
# for a prompt: that can silently accept a confirmation dialog or partial reply.
_RG_EVENT = re.compile(
    r'^[ \t]*(?:[*.\w:/ -]{1,52}[ \t]+)?%[A-Z][A-Z0-9_]{1,31}-[0-7]-[A-Z0-9_]+:[^\r\n]*$'
)

def _shell_tail(text: str) -> str:
    text = text.rstrip('\r\n \t')
    if '%' not in text:
        return text
    lines = text.replace('\r', '\n').split('\n')
    while lines and (not lines[-1].strip() or _RG_EVENT.fullmatch(lines[-1])):
        lines.pop()
    return lines[-1] if lines else ''


def has_prompt_bytes(vendor: str, data: bytes) -> bool:
    tail = data[-160:] if vendor in ('vrp', 'comware') else data[-4096:]
    # Strip ANSI bytes before prompt matching so colored prompts match reliably
    if b'\x1b' in tail:
        tail = re.sub(rb'\x1b\[[0-9;?]*[ -/]*[@-~]', b'', tail)
    if vendor in ('vrp', 'comware'):
        return bool(VRP_PROMPT_RE_B.search(tail[-96:]))
    tail = _shell_tail(tail.decode('latin1')).encode('latin1')
    if vendor in ('ios', 'rgos'):
        return bool(SHELL_PROMPT_RE_B.search(tail))
    return bool(SHELL_PROMPT_RE_B.search(tail) or VRP_PROMPT_RE_B.search(tail[-96:]))


def _prompt_tail(vendor, text):
    if vendor in ('vrp', 'comware'):
        return clean_cli_output(text)[-120:]
    return _shell_tail(clean_cli_output(text[-4096:]))


def is_config_prompt(vendor: str, text: str) -> bool:
    tail = _prompt_tail(vendor, text)
    if vendor in ('vrp', 'comware'):
        return bool(VRP_CONFIG_PROMPT_RE.search(tail))
    if vendor in ('ios', 'rgos'):
        return bool(IOS_CONFIG_PROMPT_RE.search(tail))
    return bool(VRP_CONFIG_PROMPT_RE.search(tail) or IOS_CONFIG_PROMPT_RE.search(tail))


def is_user_prompt(vendor: str, text: str) -> bool:
    tail = _prompt_tail(vendor, text)
    if vendor in ('vrp', 'comware'):
        return bool(VRP_USER_PROMPT_RE.search(tail))
    if vendor in ('ios', 'rgos'):
        return bool(IOS_PRIV_EXEC_RE.search(tail) and not IOS_CONFIG_PROMPT_RE.search(tail))
    return bool(VRP_USER_PROMPT_RE.search(tail) or IOS_PRIV_EXEC_RE.search(tail))


def is_unprivileged_prompt(vendor: str, text: str) -> bool:
    if vendor not in ('ios', 'rgos'):
        return False
    tail = _prompt_tail(vendor, text)
    return bool(IOS_USER_EXEC_RE.search(tail))


def detect_cli_error(vendor: str, output: str):
    """Inspect CLI output for vendor-specific error lines. Returns (ok: bool, error_line: str|None)."""
    cleaned = clean_cli_output(output)
    if vendor in ('vrp', 'comware'):
        m = _VRP_ERROR_RE.search(cleaned)
        if m:
            return False, m.group(0).strip()
        return True, None
    if vendor in ('ios', 'rgos'):
        m = _IOS_ERROR_RE.search(cleaned)
        if m:
            return False, m.group(0).strip()
        return True, None
    m = _VRP_ERROR_RE.search(cleaned) or _IOS_ERROR_RE.search(cleaned)
    if m:
        return False, m.group(0).strip()
    return True, None


def ping_command(vendor: str, target: str, count: int = 3) -> str:
    count = max(1, min(10, int(count)))
    if vendor in ('vrp', 'comware'):
        return f'ping -c {count} {target}'
    return f'ping {target} repeat {count}'


def tracert_command(vendor: str, target: str) -> str:
    if vendor in ('vrp', 'comware'):
        return f'tracert -m 15 {target}'
    return f'traceroute {target}'


def interface_state_commands(vendor: str, ifname: str, admin_up: bool) -> list[str]:
    profile = get_vendor(vendor)
    action = f'{profile.undo_prefix} shutdown' if admin_up else 'shutdown'
    return [f'interface {ifname}', action]
