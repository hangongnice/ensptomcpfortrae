"""V3 Structured Change Plans Engine: AI-proposed multi-stage change plans with human approval gate, pre/post health assertions, auto-snapshots, circuit-breaker, and reverse rollback."""
import json
import os
import re
import tempfile
import threading
import time
from uuid import uuid4

import vendors as vendor_lib

MAX_PLANS = 200
_PLAN_ID_RE = re.compile(r'^[a-f0-9]{32}$')
VALID_RISKS = ('low', 'medium', 'high')
_PLAN_LOCKS_GUARD = threading.Lock()
_PLAN_LOCKS: dict[str, threading.Lock] = {}


def _plan_lock(plan_id: str) -> threading.Lock:
    with _PLAN_LOCKS_GUARD:
        lock = _PLAN_LOCKS.get(plan_id)
        if lock is None:
            lock = threading.Lock()
            _PLAN_LOCKS[plan_id] = lock
        return lock


def _valid_single_line(cmd) -> bool:
    return (isinstance(cmd, str) and bool(cmd.strip()) and len(cmd) <= 4096
            and not any(c in cmd for c in '\r\n\x00'))


def _validate_checks(checks, label: str) -> list[dict]:
    if checks is None:
        return []
    if not isinstance(checks, list) or len(checks) > 10:
        raise ValueError(f'{label} 必须是最多 10 条的数组')
    out = []
    for idx, chk in enumerate(checks):
        if not isinstance(chk, dict):
            raise ValueError(f'{label}[{idx}] 必须是对象')
        cmd = chk.get('command')
        if not _valid_single_line(cmd):
            raise ValueError(f'{label}[{idx}].command 必须是有效单行命令')
        item = {'command': cmd.strip()}
        if chk.get('expect_contains') is not None:
            if not isinstance(chk['expect_contains'], str) or len(chk['expect_contains']) > 200:
                raise ValueError(f'{label}[{idx}].expect_contains 无效')
            if chk['expect_contains'].startswith('re:'):
                try:
                    re.compile(chk['expect_contains'][3:], re.I | re.M)
                except re.error as exc:
                    raise ValueError(f'{label}[{idx}].expect_contains 正则语法错误: {exc}') from exc
            item['expect_contains'] = chk['expect_contains']
        if chk.get('expect_not_contains') is not None:
            if not isinstance(chk['expect_not_contains'], str) or len(chk['expect_not_contains']) > 200:
                raise ValueError(f'{label}[{idx}].expect_not_contains 无效')
            if chk['expect_not_contains'].startswith('re:'):
                try:
                    re.compile(chk['expect_not_contains'][3:], re.I | re.M)
                except re.error as exc:
                    raise ValueError(f'{label}[{idx}].expect_not_contains 正则语法错误: {exc}') from exc
            item['expect_not_contains'] = chk['expect_not_contains']
        out.append(item)
    return out


def validate_change_plan_input(data: dict, *, created_by: str = 'Web') -> dict:
    if not isinstance(data, dict):
        raise ValueError('变更工单数据必须是 JSON 对象')
    title = data.get('title')
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 120:
        raise ValueError('工单标题须为 1–120 个字符')
    summary = str(data.get('summary') or '').strip()[:1000]
    risk_level = str(data.get('risk_level') or 'medium').lower()
    if risk_level not in VALID_RISKS:
        risk_level = 'medium'

    raw_stages = data.get('stages')
    if not isinstance(raw_stages, list) or not raw_stages or len(raw_stages) > 20:
        raise ValueError('stages 必须是 1–20 个执行阶段')

    stages = []
    for s_idx, st in enumerate(raw_stages):
        if not isinstance(st, dict):
            raise ValueError(f'stages[{s_idx}] 必须是对象')
        s_name = str(st.get('name') or f'阶段 {s_idx + 1}').strip()[:80]
        raw_tasks = st.get('tasks')
        if not isinstance(raw_tasks, list) or not raw_tasks or len(raw_tasks) > 50:
            raise ValueError(f'阶段「{s_name}」必须包含 1–50 个设备任务')
        tasks = []
        for t_idx, tk in enumerate(raw_tasks):
            if not isinstance(tk, dict):
                raise ValueError(f'stages[{s_idx}].tasks[{t_idx}] 必须是对象')
            path = tk.get('path')
            if not isinstance(path, str) or not path.strip():
                raise ValueError(f'stages[{s_idx}].tasks[{t_idx}] 缺少目标设备 path')
            mode = str(tk.get('mode') or 'config').lower()
            if mode not in ('config', 'commands'):
                raise ValueError('任务 mode 必须是 config 或 commands')
            commands = tk.get('commands')
            if not isinstance(commands, list) or not commands or len(commands) > 100 or not all(_valid_single_line(c) for c in commands):
                raise ValueError(f'设备 {path} 的 commands 必须是 1–100 条有效单行命令')
            rollback = tk.get('rollback_commands') or []
            if not isinstance(rollback, list) or len(rollback) > 100 or not all(_valid_single_line(c) for c in rollback):
                raise ValueError(f'设备 {path} 的 rollback_commands 格式无效')
            tasks.append({
                'task_id': f's{s_idx + 1}-t{t_idx + 1}',
                'path': path.strip(),
                'device_name': str(tk.get('device_name') or path.strip())[:64],
                'mode': mode,
                'commands': [c.strip() for c in commands],
                'rollback_commands': [c.strip() for c in rollback],
                'pre_checks': _validate_checks(tk.get('pre_checks'), 'pre_checks'),
                'post_checks': _validate_checks(tk.get('post_checks'), 'post_checks'),
                'auto_save': bool(tk.get('auto_save', False)),
                'status': 'pending',
                'executed': False,
                'rolled_back': False,
                'pre_results': [],
                'exec_result': None,
                'post_results': [],
                'rollback_result': None,
                'error': '',
            })
        stages.append({
            'stage_id': f'stage-{s_idx + 1}',
            'name': s_name,
            'status': 'pending',
            'tasks': tasks,
        })

    now = time.strftime('%Y-%m-%d %H:%M:%S')
    return {
        'id': uuid4().hex,
        'title': title.strip(),
        'summary': summary,
        'risk_level': risk_level,
        'created_by': created_by,
        'created_at': now,
        'updated_at': now,
        'status': 'draft',
        'pause_between_stages': bool(data.get('pause_between_stages', False)),
        'stages': stages,
        'baseline_snapshots': {},
        'post_snapshots': {},
        'execution_log': [],
    }


def evaluate_check(output: str, check: dict) -> dict:
    """Evaluate a pre-check or post-check assertion against cleaned CLI output."""
    cleaned = vendor_lib.clean_cli_output(output)
    passed = True
    reasons = []
    exp = check.get('expect_contains')
    if exp:
        if exp.startswith('re:'):
            if not re.search(exp[3:], cleaned, re.I | re.M):
                passed = False
                reasons.append(f'未匹配正则 {exp[3:]}')
        elif exp.lower() not in cleaned.lower():
            passed = False
            reasons.append(f'输出未包含 "{exp}"')
    not_exp = check.get('expect_not_contains')
    if not_exp:
        if not_exp.startswith('re:'):
            if re.search(not_exp[3:], cleaned, re.I | re.M):
                passed = False
                reasons.append(f'命中禁止正则 {not_exp[3:]}')
        elif not_exp.lower() in cleaned.lower():
            passed = False
            reasons.append(f'输出包含禁止内容 "{not_exp}"')
    return {
        'command': check['command'],
        'passed': passed,
        'reason': '; '.join(reasons) if reasons else '断言通过',
        'excerpt': cleaned.strip()[-260:],
    }


def _write_json_atomic(path: str, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix='.ensp-cp-', suffix='.tmp', dir=os.path.dirname(path))
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def _plan_path(plans_dir: str, plan_id: str) -> str:
    if not isinstance(plan_id, str) or not _PLAN_ID_RE.fullmatch(plan_id):
        raise ValueError('变更工单 ID 无效')
    return os.path.join(plans_dir, f'{plan_id}.json')


def list_plans(plans_dir: str) -> list[dict]:
    if not os.path.isdir(plans_dir):
        return []
    items = []
    for fname in os.listdir(plans_dir):
        if not fname.endswith('.json'):
            continue
        try:
            with open(os.path.join(plans_dir, fname), 'r', encoding='utf-8') as f:
                p = json.load(f)
            if isinstance(p, dict) and p.get('id'):
                items.append(p)
        except Exception:
            continue
    items.sort(key=lambda x: x.get('created_at', ''), reverse=True)
    return items[:MAX_PLANS]


def get_plan(plans_dir: str, plan_id: str) -> dict:
    fp = _plan_path(plans_dir, plan_id)
    if not os.path.exists(fp):
        raise LookupError('变更工单不存在')
    with open(fp, 'r', encoding='utf-8') as f:
        return json.load(f)


def save_plan(plans_dir: str, plan: dict) -> dict:
    plan['updated_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    _write_json_atomic(_plan_path(plans_dir, plan['id']), plan)
    return plan


def delete_plan(plans_dir: str, plan_id: str) -> dict:
    fp = _plan_path(plans_dir, plan_id)
    if not os.path.exists(fp):
        raise LookupError('变更工单不存在')
    os.unlink(fp)
    return {'success': True, 'id': plan_id}


def _applied(result):
    """A completed apply step must not be repeated just to recheck or save."""
    return bool(result and result.get('success')
                and result.get('config_ok') is not False
                and result.get('command_ok') is not False
                and result.get('code') != 'OUTCOME_UNKNOWN'
                and all(row.get('command_ok') is not False for row in result.get('results', [])))


def run_change_plan(
    plans_dir: str,
    plan_id: str,
    *,
    send_command_fn,
    send_commands_fn,
    send_config_fn,
    save_fn,
    capture_snapshot_fn,
    emit_fn=None,
    before_task_fn=None,
    before_start_fn=None,
    stage_index: int | None = None,
    confirm_dangerous: bool = True,
    ignore_stage_pauses: bool = False,
) -> dict:
    """Execute an approved change plan stage-by-stage with baseline snapshots, pre/post checks, and circuit-breaker."""
    lock = _plan_lock(plan_id)
    if not lock.acquire(blocking=False):
        raise ValueError('该变更工单正在执行中')
    try:
        plan = get_plan(plans_dir, plan_id)
        if plan['status'] == 'running':
            raise ValueError('该变更工单正在执行中')

        if stage_index is not None and not 0 <= stage_index < len(plan['stages']):
            raise ValueError('指定的执行阶段不存在')
        if plan['status'] == 'completed' or (stage_index is not None and plan['stages'][stage_index]['status'] == 'ok'):
            raise ValueError('工单或指定阶段已完成，无需重复执行')
        if plan['status'] in ('rolled_back', 'rollback_partial'):
            raise ValueError('工单已进入回滚流程，请另建工单进行变更')
        if any(task['status'] == 'unknown' for stage in plan['stages'] for task in stage['tasks']):
            raise ValueError('上次操作结果未知，请先核查设备状态，不可直接重发')
        if before_start_fn:
            before_start_fn()

        def log_step(msg: str):
            plan['execution_log'].append(f"[{time.strftime('%H:%M:%S')}] {msg}")
            save_plan(plans_dir, plan)
            if emit_fn:
                emit_fn('change_plan_updated', plan)

        plan['status'] = 'running'
        log_step(f"开始执行变更工单：{plan['title']}")
        if plan.get('approval_mode') == 'full_auto':
            log_step('全自动放行模式已批准本工单，跳过阶段间人工暂停')

        try:
            # 1. Capture baseline snapshots for all unique target devices not yet backed up
            all_paths = list(dict.fromkeys(
                t['path'] for st in plan['stages'] for t in st['tasks']
            ))
            for p in all_paths:
                if p not in plan['baseline_snapshots']:
                    snap = capture_snapshot_fn(p, label=f"工单变更前-{plan['title'][:24]}")
                    if snap.get('success') and snap.get('snapshot'):
                        plan['baseline_snapshots'][p] = snap['snapshot']['id']
                        log_step(f"已抓取 {p} 变更前基线快照 ({snap['snapshot']['id'][:8]})")
                    else:
                        log_step(f"提示：{p} 基线快照未生成（{snap.get('error', '未连接或不支持')}）")

            # 2. Execute stages sequentially with circuit-breaker
            indices = [stage_index] if stage_index is not None else list(range(len(plan['stages'])))
            halted = False
            for idx in indices:
                if idx < 0 or idx >= len(plan['stages']):
                    continue
                stage = plan['stages'][idx]
                if stage['status'] == 'ok':
                    continue
                stage['status'] = 'running'
                log_step(f"进入阶段 {idx + 1}/{len(plan['stages'])}：{stage['name']}")
                stage_failed = False

                for task in stage['tasks']:
                    if task['status'] == 'ok':
                        continue
                    if before_task_fn:
                        before_task_fn()
                    path = task['path']
                    task['status'] = 'running'
                    task['error'] = ''
                    task['post_results'] = []
                    save_plan(plans_dir, plan)
                    if not _applied(task.get('exec_result')):
                        task['pre_results'] = []

                        # 2a. Pre-checks gate
                        pre_ok = True
                        for chk in task['pre_checks']:
                            res = send_command_fn(path, chk['command'], timeout=12)
                            if not res.get('success'):
                                task['pre_results'].append({'command': chk['command'], 'passed': False, 'reason': res.get('error', '命令失败'), 'excerpt': ''})
                                pre_ok = False
                                break
                            ev = evaluate_check(res.get('output', ''), chk)
                            task['pre_results'].append(ev)
                            if not ev['passed']:
                                pre_ok = False
                                break
                        if not pre_ok:
                            task['status'] = 'error'
                            task['error'] = '前置健康校验未通过，已阻断配置下发'
                            stage_failed = True
                            log_step(f"阻断：{path} 前置检查失败，跳过下发")
                            break

                        # 2b. Apply incremental commands/config
                        if task['mode'] == 'config':
                            exec_res = send_config_fn(path, task['commands'], timeout=15, confirm_dangerous=confirm_dangerous)
                        else:
                            exec_res = send_commands_fn(path, task['commands'], timeout=15, stop_on_error=True, confirm_dangerous=confirm_dangerous)
                        task['exec_result'] = exec_res
                        task['executed'] = True
                        if not _applied(exec_res):
                            task['status'] = 'unknown' if exec_res.get('code') == 'OUTCOME_UNKNOWN' else 'error'
                            task['error'] = exec_res.get('error') or '变更命令执行出错'
                            stage_failed = True
                            log_step(f"熔断：{path} 变更下发失败（{task['error']}）")
                            break

                        save_plan(plans_dir, plan)
                    else:
                        log_step(f"继续验收：{path} 已确认下发成功，跳过重复下发")

                    # 2c. Post-checks verification
                    post_ok = True
                    for chk in task['post_checks']:
                        res = send_command_fn(path, chk['command'], timeout=15)
                        if not res.get('success'):
                            task['post_results'].append({'command': chk['command'], 'passed': False, 'reason': res.get('error', '校验命令失败'), 'excerpt': ''})
                            post_ok = False
                            break
                        ev = evaluate_check(res.get('output', ''), chk)
                        task['post_results'].append(ev)
                        if not ev['passed']:
                            post_ok = False
                            break
                    if not post_ok:
                        task['status'] = 'error'
                        task['error'] = '变更后验收断言未通过，已触发熔断暂停后续阶段'
                        stage_failed = True
                        log_step(f"熔断：{path} 后置验收断言失败，请审阅并决定是否一键回滚")
                        break

                    if task.get('auto_save'):
                        save_res = save_fn(path, timeout=30)
                        save_bad = (
                            not isinstance(save_res, dict)
                            or not save_res.get('success')
                            or save_res.get('command_ok') is False
                            or save_res.get('code') == 'OUTCOME_UNKNOWN'
                        )
                        if save_bad:
                            err_msg = (save_res.get('error') or save_res.get('error_line') or '配置自动保存失败') if isinstance(save_res, dict) else '配置自动保存失败'
                            task['status'] = 'unknown' if isinstance(save_res, dict) and save_res.get('code') == 'OUTCOME_UNKNOWN' else 'error'
                            task['error'] = err_msg
                            stage_failed = True
                            log_step(f"熔断：{path} 自动保存失败（{err_msg}）")
                            break

                    task['status'] = 'ok'
                    log_step(f"完成：{path} 变更与验收全部通过")

                stage['status'] = 'error' if stage_failed else 'ok'
                if stage_failed:
                    halted = True
                    break
                if (plan.get('pause_between_stages') and not ignore_stage_pauses
                        and idx < len(plan['stages']) - 1 and stage_index is None):
                    plan['status'] = 'paused_for_review'
                    log_step(f"阶段「{stage['name']}」通过，按策略暂停等待人工确认进入下一阶段")
                    return {'success': True, 'plan': plan}

            # 3. Capture post-change snapshots for executed devices
            executed_paths = list(dict.fromkeys(
                t['path'] for st in plan['stages'] for t in st['tasks'] if t.get('executed')
            ))
            for p in executed_paths:
                snap = capture_snapshot_fn(p, label=f"工单变更后-{plan['title'][:24]}")
                if snap.get('success') and snap.get('snapshot'):
                    plan['post_snapshots'][p] = snap['snapshot']['id']

            all_done = all(st['status'] == 'ok' for st in plan['stages'])
            plan['status'] = 'paused_on_error' if halted else ('completed' if all_done else 'paused_for_review')
            log_step(f"工单阶段执行结束，当前状态：{plan['status']}")
            return {'success': not halted, 'plan': plan}
        except Exception as exc:
            for st in plan.get('stages', []):
                if st.get('status') == 'running':
                    st['status'] = 'error'
                for tk in st.get('tasks', []):
                    if tk.get('status') == 'running':
                        tk['status'] = 'error'
                        tk['error'] = str(exc)
            plan['status'] = 'paused_on_error'
            log_step(f"工单执行异常中止：{exc}")
            raise
    finally:
        lock.release()


def rollback_change_plan(
    plans_dir: str,
    plan_id: str,
    *,
    send_commands_fn,
    send_config_fn,
    capture_snapshot_fn,
    emit_fn=None,
    before_task_fn=None,
    before_start_fn=None,
) -> dict:
    """Roll back executed tasks in reverse stage order using each task's rollback_commands."""
    lock = _plan_lock(plan_id)
    if not lock.acquire(blocking=False):
        raise ValueError('该变更工单正在执行中')
    try:
        plan = get_plan(plans_dir, plan_id)
        if plan['status'] == 'running':
            raise ValueError('该变更工单正在执行中')
        remaining = [task for stage in plan['stages'] for task in stage['tasks']
                     if task.get('executed') and not task.get('rolled_back') and task.get('rollback_commands')]
        if not remaining:
            raise ValueError('没有需要回滚的已执行任务或任务未提供 rollback_commands')
        if any((task.get('rollback_result') or {}).get('code') == 'OUTCOME_UNKNOWN' for task in remaining):
            raise ValueError('上次回滚结果未知，请先核查设备状态，不可直接重发')
        if before_start_fn:
            before_start_fn()
        results = []
        any_err = False

        def log_step(msg: str):
            plan['execution_log'].append(f"[{time.strftime('%H:%M:%S')}] {msg}")
            save_plan(plans_dir, plan)
            if emit_fn:
                emit_fn('change_plan_updated', plan)

        log_step('开始按逆序执行一键回滚…')
        try:
            for stage in reversed(plan['stages']):
                for task in reversed(stage['tasks']):
                    if not task.get('executed') or task.get('rolled_back') or not task.get('rollback_commands'):
                        continue
                    if before_task_fn:
                        before_task_fn()
                    path = task['path']
                    if task['mode'] == 'config':
                        rb = send_config_fn(path, task['rollback_commands'], timeout=15, confirm_dangerous=True)
                    else:
                        rb = send_commands_fn(path, task['rollback_commands'], timeout=15, stop_on_error=False, confirm_dangerous=True)
                    task['rollback_result'] = rb
                    ok = _applied(rb)
                    if ok:
                        task['rolled_back'] = True
                        task['status'] = 'rolled_back'
                        log_step(f"已回滚 {path}")
                    else:
                        any_err = True
                        log_step(f"回滚警告：{path} 回滚未完全确认（{rb.get('error', '')}）")
                    results.append({'path': path, 'success': bool(ok), 'result': rb})
                    snap = capture_snapshot_fn(path, label=f"工单回滚后-{plan['title'][:24]}")
                    if snap.get('success') and snap.get('snapshot'):
                        plan['post_snapshots'][path] = snap['snapshot']['id']

                if any(t.get('rolled_back') for t in stage['tasks']):
                    stage['status'] = 'rolled_back'

            plan['status'] = 'rolled_back' if not any_err else 'rollback_partial'
            log_step(f"回滚结束：{plan['status']}")
            return {'success': not any_err, 'plan': plan, 'results': results}
        except ValueError:
            raise
        except Exception as exc:
            plan['status'] = 'rollback_partial'
            log_step(f"回滚异常中止：{exc}")
            raise
    finally:
        lock.release()
