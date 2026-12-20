"""Hardware safety guardrails: environment tiers, read-only mode, and dangerous command checks."""
import re

VALID_ENVS = ('simulator', 'lab_hw', 'prod_hw', 'full_auto')
VALID_APPROVAL_MODES = ('manual', 'full_auto')
ENV_LABELS = {
    'simulator': '模拟器',
    'lab_hw': '真机实验',
    'prod_hw': '生产真机',
    'full_auto': '全自动放行',
}

DEFAULT_DANGEROUS_RULES = [
    {'id': 'reboot', 'label': '设备重启 (reboot / reload)', 'pattern': r'^\s*(?:reboot|reload)\b', 'enabled': True},
    {'id': 'erase', 'label': '清除启动配置 (reset saved / write erase)', 'pattern': r'(?:reset\s+saved-configuration|write\s+erase|erase\s+startup-config)', 'enabled': True},
    {'id': 'format', 'label': '格式化存储介质 (format)', 'pattern': r'^\s*format\b', 'enabled': True},
    {'id': 'force_del', 'label': '强制删除文件 (delete /unreserved)', 'pattern': r'delete\s+/(?:unreserved|force)\b', 'enabled': True},
    {'id': 'shutdown', 'label': '关闭接口 (shutdown)', 'pattern': r'^\s*shutdown\b', 'enabled': True},
    {'id': 'del_vlanif', 'label': '删除三层接口 (undo/no interface vlan)', 'pattern': r'^\s*(?:undo|no)\s+interface\s+(?:vlanif|vlan|loopback)\b', 'enabled': True},
    {'id': 'del_vlan', 'label': '删除 VLAN (undo/no vlan)', 'pattern': r'^\s*(?:undo|no)\s+vlan\b', 'enabled': True},
    {'id': 'del_routing', 'label': '删除路由协议进程 (undo/no ospf/bgp)', 'pattern': r'^\s*(?:undo|no)\s+(?:ospf|bgp|router\s+(?:ospf|bgp|isis|rip|eigrp))\b', 'enabled': True},
    {'id': 'reset_routing', 'label': '重置路由邻居/进程 (reset/clear bgp/ospf)', 'pattern': r'^\s*(?:reset\s+(?:bgp|ospf|isis)|clear\s+ip\s+(?:bgp|ospf))\b', 'enabled': True},
    {'id': 'trunk_overwrite', 'label': '覆盖 Trunk VLAN 列表 (switchport trunk allowed vlan)', 'pattern': r'^\s*switchport\s+trunk\s+allowed\s+vlan\s+(?!add\b|remove\b|all\b|none\b|except\b)\d', 'enabled': True},
]

_READ_ONLY_ALLOWED_RE = re.compile(
    r'^\s*(?:display|dis|show|sh|ping|tracert|traceroute|dir|pwd|more|screen-length\s+0|terminal\s+length\s+0)\b',
    re.IGNORECASE,
)


def default_policy() -> dict:
    return {
        'enabled': True,
        'global_read_only': False,
        'protect_simulators': False,
        'auto_snapshot_hardware': True,
        'approval_mode': 'manual',
        'rules': [dict(r) for r in DEFAULT_DANGEROUS_RULES],
    }


def normalize_policy(raw) -> dict:
    base = default_policy()
    if not isinstance(raw, dict):
        return base
    approval_mode = raw.get('approval_mode', base['approval_mode'])
    if approval_mode not in VALID_APPROVAL_MODES:
        approval_mode = base['approval_mode']
    policy = {
        'enabled': bool(raw.get('enabled', base['enabled'])),
        'global_read_only': bool(raw.get('global_read_only', base['global_read_only'])),
        'protect_simulators': bool(raw.get('protect_simulators', base['protect_simulators'])),
        'auto_snapshot_hardware': bool(raw.get('auto_snapshot_hardware', base['auto_snapshot_hardware'])),
        'approval_mode': approval_mode,
        'rules': [],
    }
    raw_rules = raw.get('rules')
    if isinstance(raw_rules, list) and raw_rules:
        seen = set()
        for idx, item in enumerate(raw_rules[:50]):
            if not isinstance(item, dict):
                continue
            pattern = item.get('pattern')
            label = item.get('label')
            if not isinstance(pattern, str) or not pattern.strip() or len(pattern) > 240:
                continue
            try:
                re.compile(pattern, re.IGNORECASE)
            except re.error:
                continue
            rid = str(item.get('id') or f'rule-{idx + 1}')[:40]
            if rid in seen:
                rid = f'{rid}-{idx + 1}'
            seen.add(rid)
            policy['rules'].append({
                'id': rid,
                'label': (str(label).strip() if label else pattern)[:80],
                'pattern': pattern.strip(),
                'enabled': bool(item.get('enabled', True)),
            })
    if not policy['rules']:
        policy['rules'] = base['rules']
    return policy


def validate_policy_update(data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError('安全策略必须是对象')
    approval_mode = data.get('approval_mode')
    if approval_mode is not None and approval_mode not in VALID_APPROVAL_MODES:
        raise ValueError('审批模式必须是 manual（人工审批）或 full_auto（全自动放行）')
    rules = data.get('rules')
    if rules is not None:
        if not isinstance(rules, list) or len(rules) > 50:
            raise ValueError('规则列表最多 50 条')
        for idx, r in enumerate(rules):
            if not isinstance(r, dict):
                raise ValueError(f'rules[{idx}] 必须是对象')
            pat = r.get('pattern')
            if not isinstance(pat, str) or not pat.strip() or len(pat) > 240:
                raise ValueError(f'rules[{idx}].pattern 无效')
            try:
                re.compile(pat, re.IGNORECASE)
            except re.error as exc:
                raise ValueError(f'rules[{idx}] 正则语法错误: {exc}') from exc
    return normalize_policy(data)


def is_read_only_command(command: str) -> bool:
    if not isinstance(command, str):
        return False
    return bool(_READ_ONLY_ALLOWED_RE.match(command.strip()))


def match_dangerous_commands(policy: dict, commands: list[str]) -> list[dict]:
    if not policy.get('enabled', True):
        return []
    compiled = []
    for rule in policy.get('rules', []):
        if not rule.get('enabled', True):
            continue
        try:
            compiled.append((rule, re.compile(rule['pattern'], re.IGNORECASE)))
        except re.error:
            continue
    hits = []
    for cmd in commands:
        text = str(cmd or '').strip()
        if not text:
            continue
        # Never flag explicit recovery commands like "undo shutdown" or "no shutdown"
        low = text.lower()
        for rule, rx in compiled:
            if rule.get('id') == 'shutdown' and (low.startswith('undo ') or low.startswith('no ')):
                continue
            if rx.search(text):
                hits.append({'command': text, 'rule_id': rule['id'], 'label': rule['label']})
                break
    return hits


def check_command_safety(
    policy: dict,
    *,
    env: str = 'simulator',
    read_only: bool = False,
    commands: list[str],
    mode: str = 'command',
    confirm_dangerous: bool = False,
) -> dict:
    """Evaluate global discovery read-only lock, per-device read-only lock, and dangerous command guardrails."""
    global_ro = bool(policy.get('global_read_only', False))
    if global_ro or read_only:
        code = 'GLOBAL_READ_ONLY_ACTIVE' if global_ro else 'READ_ONLY_BLOCKED'
        prefix = '全局只读测绘模式已开启' if global_ro else '该设备已开启只读保护模式'
        if mode in ('config', 'save', 'interactive'):
            return {
                'allowed': False,
                'code': code,
                'error': f'{prefix}，禁止下发配置或交互变更命令',
            }
        blocked = [c for c in commands if not is_read_only_command(c)]
        if blocked:
            return {
                'allowed': False,
                'code': code,
                'error': f'{prefix}，已拦截非查询命令：{blocked[0]}',
                'blocked': blocked,
            }

    # Device-level full_auto waives only the dangerous-command confirmation.
    # Global/per-device read-only checks above always retain highest priority.
    guard_applies = env != 'full_auto' and (
        env in ('lab_hw', 'prod_hw') or bool(policy.get('protect_simulators'))
    )
    if guard_applies and not confirm_dangerous:
        hits = match_dangerous_commands(policy, commands)
        if hits:
            labels = '、'.join(dict.fromkeys(h['label'] for h in hits))
            tier = ENV_LABELS.get(env, env)
            return {
                'allowed': False,
                'code': 'DANGEROUS_CONFIRM_REQUIRED',
                'error': f'安全护栏已拦截高危命令（{tier} · {labels}），请确认风险后重试',
                'matched': hits,
                'env': env,
            }
    return {'allowed': True}
