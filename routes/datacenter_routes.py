"""Flask Blueprint for safety policy, onboarding, snapshots, Network Atlas, and Change Plans."""
from concurrent.futures import ThreadPoolExecutor
import threading

from flask import Blueprint, jsonify, request

import atlas as atlas_lib
import change_plans as cp_lib
import onboarding
import pro_config


def create_datacenter_blueprint(svc):
    bp = Blueprint('datacenter_routes', __name__)

    def full_auto_enabled():
        return svc.safety_policy.get('approval_mode') == 'full_auto'

    def run_saved_plan(plan_id, *, stage_index=None, ignore_stage_pauses=False, unlock=False):
        saved_plan = cp_lib.get_plan(svc.CHANGE_PLANS_DIR, plan_id)
        svc._assert_plan_platform(saved_plan)
        return cp_lib.run_change_plan(
            svc.CHANGE_PLANS_DIR,
            plan_id,
            send_command_fn=lambda p, cmd, timeout=12: svc.send_command(p, cmd, timeout=timeout, source='ChangePlan'),
            send_commands_fn=lambda p, cmds, timeout=15, stop_on_error=True, confirm_dangerous=True:
                svc.send_commands(p, cmds, timeout=timeout, stop_on_error=stop_on_error, confirm_dangerous=confirm_dangerous, source='ChangePlan'),
            send_config_fn=lambda p, cmds, timeout=15, confirm_dangerous=True:
                svc.send_config(p, cmds, timeout=timeout, confirm_dangerous=confirm_dangerous, source='ChangePlan', auto_snapshot=False),
            save_fn=lambda p, timeout=30: svc.save_device_config(p, timeout=timeout, source='ChangePlan'),
            capture_snapshot_fn=lambda p, label='': svc.capture_snapshot(p, label=label, timeout=25, source='ChangePlan'),
            emit_fn=lambda ev, payload: svc.socketio.emit(ev, payload),
            before_task_fn=lambda: svc._assert_plan_platform(saved_plan),
            before_start_fn=(lambda: svc.set_global_read_only(False)) if unlock else None,
            stage_index=stage_index,
            confirm_dangerous=True,
            ignore_stage_pauses=ignore_stage_pauses,
        )

    def start_auto_execution(plan_id):
        def runner():
            try:
                run_saved_plan(plan_id, ignore_stage_pauses=True)
            except Exception:
                # run_change_plan persists paused_on_error before re-raising execution failures.
                svc.log.exception('全自动变更工单执行失败：%s', plan_id)

        threading.Thread(
            target=runner,
            name=f'change-plan-auto-{plan_id[:8]}',
            daemon=True,
        ).start()

    @bp.route('/api/safety', methods=['GET', 'PUT'])
    def api_safety():
        if request.method == 'GET':
            return jsonify(svc.get_safety_policy())
        data = request.get_json(silent=True) or {}
        if svc._api_source() == 'MCP' and 'approval_mode' in data:
            return jsonify(
                success=False,
                code='APPROVAL_MODE_WEB_ONLY',
                error='审批模式只能由 Web 工作台修改，AI 不得自行开启或关闭全自动放行',
            ), 403
        try:
            return jsonify(svc.update_safety_policy(data))
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        except OSError:
            svc.log.exception('安全策略保存失败')
            return jsonify(success=False, error='安全策略保存失败，请检查磁盘权限'), 500

    @bp.route('/api/safety/global_readonly', methods=['POST'])
    def api_global_readonly():
        data = request.get_json(silent=True) or {}
        if 'enabled' not in data:
            return jsonify(success=False, error='请指定 enabled 布尔值'), 400
        try:
            return jsonify(svc.set_global_read_only(bool(data['enabled'])))
        except OSError:
            return jsonify(success=False, error='保存全局只读状态失败'), 500

    @bp.route('/api/onboarding/csv_template', methods=['GET'])
    def api_onboarding_csv_template():
        return jsonify(success=True, template=onboarding.CSV_TEMPLATE)

    @bp.route('/api/onboarding/import_csv', methods=['POST'])
    def api_onboarding_import_csv():
        try:
            return jsonify(svc.batch_import_csv_devices(request.get_json(silent=True) or {}))
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400

    @bp.route('/api/onboarding/scan_subnet', methods=['POST'])
    def api_onboarding_scan_subnet():
        try:
            return jsonify(svc.scan_management_subnet(request.get_json(silent=True) or {}))
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400

    @bp.route('/api/onboarding/probe_serial', methods=['POST'])
    def api_onboarding_probe_serial():
        try:
            return jsonify(svc.probe_serial_devices(request.get_json(silent=True) or {}))
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400

    @bp.route('/api/snapshots', methods=['GET'])
    def api_list_snapshots():
        path = request.args.get('path') or None
        return jsonify(svc.list_snapshots(path=path))

    @bp.route('/api/snapshots/capture', methods=['POST'])
    def api_capture_snapshots():
        data = request.get_json(silent=True) or {}
        source = svc._api_source()
        label = data.get('label', '')
        command = data.get('command')
        timeout = svc._clamp_timeout(data.get('timeout'), 30)
        paths = data.get('paths')
        if isinstance(paths, list):
            unique_paths = list(dict.fromkeys(p for p in paths if isinstance(p, str) and p.strip()))
            if not unique_paths:
                return jsonify(success=False, error='请至少选择一台设备'), 400
            if len(unique_paths) > 50:
                return jsonify(success=False, error='单次最多抓取 50 台设备快照'), 400
            with ThreadPoolExecutor(max_workers=min(len(unique_paths), 8)) as executor:
                results = list(executor.map(
                    lambda p: svc.capture_snapshot(p, label=label, command=command, timeout=timeout, source=source),
                    unique_paths,
                ))
            succeeded = sum(1 for item in results if item.get('success'))
            return jsonify(success=True, total=len(results), succeeded=succeeded, results=results)
        path = data.get('path')
        res = svc.capture_snapshot(path, label=label, command=command, timeout=timeout, source=source)
        return jsonify(res), (200 if res.get('success') else 400)

    @bp.route('/api/snapshots/diff', methods=['POST'])
    def api_diff_snapshots():
        data = request.get_json(silent=True) or {}
        left_id = data.get('left_id')
        right_id = data.get('right_id')
        try:
            return jsonify(svc.diff_snapshots(left_id, right_id))
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        except LookupError as exc:
            return jsonify(success=False, error=str(exc)), 404

    @bp.route('/api/snapshots/<snap_id>', methods=['GET', 'DELETE'])
    def api_snapshot_detail(snap_id):
        if request.method == 'GET':
            try:
                return jsonify(svc.get_snapshot(snap_id))
            except ValueError as exc:
                return jsonify(success=False, error=str(exc)), 400
            except LookupError as exc:
                return jsonify(success=False, error=str(exc)), 404
        try:
            result = svc.delete_snapshot(snap_id)
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        except LookupError as exc:
            return jsonify(success=False, error=str(exc)), 404
        svc.socketio.emit('snapshot_deleted', {'id': snap_id})
        return jsonify(result)

    @bp.route('/api/atlas/build', methods=['POST'])
    def api_atlas_build():
        data = request.get_json(silent=True) or {}
        try:
            result = svc.build_datacenter_atlas(
                paths=data.get('paths'),
                timeout=svc._clamp_timeout(data.get('timeout'), 12),
                scopes=data.get('scopes'),
                silent=bool(data.get('silent', True)),
            )
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        return jsonify(result), (200 if result.get('success') else 400)

    @bp.route('/api/atlas/latest', methods=['GET'])
    def api_atlas_latest():
        latest = atlas_lib.load_latest_atlas(svc.ATLAS_DIR)
        if latest is None:
            return jsonify(success=True, atlas=None, message='尚未执行过机房全景测绘')
        section = (request.args.get('section') or 'all').strip().lower()
        if section == 'all':
            return jsonify(success=True, atlas=latest)
        if section == 'summary':
            return jsonify(
                success=True,
                id=latest.get('id'),
                created_at=latest.get('created_at'),
                summary=latest.get('summary'),
                anomaly_count=len(latest.get('anomalies') or []),
            )
        if section == 'markdown':
            return jsonify(
                success=True,
                id=latest.get('id'),
                created_at=latest.get('created_at'),
                markdown=latest.get('markdown', ''),
            )
        if section in ('devices', 'anomalies', 'topology'):
            return jsonify(
                success=True,
                id=latest.get('id'),
                created_at=latest.get('created_at'),
                **{section: latest.get(section)},
            )
        return jsonify(success=False, error='无效的 section 参数'), 400

    @bp.route('/api/atlas/config_section', methods=['POST'])
    def api_atlas_config_section():
        data = request.get_json(silent=True) or {}
        try:
            res = svc.query_device_config_section(
                data.get('path', ''),
                data.get('query', ''),
                max_lines=data.get('max_lines', 160),
                refresh=bool(data.get('refresh', False)),
            )
            return jsonify(res)
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400

    @bp.route('/api/change_plans', methods=['GET', 'POST'])
    def api_change_plans():
        if request.method == 'GET':
            return jsonify(success=True, plans=cp_lib.list_plans(svc.CHANGE_PLANS_DIR))
        try:
            plan = cp_lib.validate_change_plan_input(
                request.get_json(silent=True) or {}, created_by=svc._api_source(),
            )
            if svc._has_pro_tasks(plan):
                plan['pro_platform'] = pro_config.get_pro()['base_url']
            with svc._lock:
                for st in plan['stages']:
                    for tk in st['tasks']:
                        tk['device_name'] = svc._device_info(tk['path'])['name']
            auto_execute = svc._api_source() == 'MCP' and full_auto_enabled()
            if auto_execute:
                plan['approval_mode'] = 'full_auto'
                plan['pause_between_stages'] = False
            cp_lib.save_plan(svc.CHANGE_PLANS_DIR, plan)
            svc.socketio.emit('change_plan_created', plan)
            if auto_execute:
                start_auto_execution(plan['id'])
                plan = cp_lib.get_plan(svc.CHANGE_PLANS_DIR, plan['id'])
            return jsonify(
                success=True,
                plan=plan,
                approval_mode='full_auto' if auto_execute else 'manual',
                auto_execution_started=auto_execute,
            ), 201
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400

    @bp.route('/api/change_plans/<plan_id>', methods=['GET', 'PUT', 'DELETE'])
    def api_change_plan_item(plan_id):
        if request.method == 'GET':
            try:
                return jsonify(success=True, plan=cp_lib.get_plan(svc.CHANGE_PLANS_DIR, plan_id))
            except ValueError as exc:
                return jsonify(success=False, error=str(exc)), 400
            except LookupError as exc:
                return jsonify(success=False, error=str(exc)), 404
        if request.method == 'PUT':
            try:
                existing = cp_lib.get_plan(svc.CHANGE_PLANS_DIR, plan_id)
                if existing.get('status') == 'running':
                    return jsonify(success=False, error='执行中的工单不可修改'), 409
                rebuilt = cp_lib.validate_change_plan_input(
                    request.get_json(silent=True) or {}, created_by=existing.get('created_by', 'Web'),
                )
                if svc._has_pro_tasks(rebuilt):
                    rebuilt['pro_platform'] = existing.get('pro_platform') or pro_config.get_pro()['base_url']
                rebuilt['id'] = existing['id']
                rebuilt['created_at'] = existing['created_at']
                with svc._lock:
                    for st in rebuilt['stages']:
                        for tk in st['tasks']:
                            tk['device_name'] = svc._device_info(tk['path'])['name']
                cp_lib.save_plan(svc.CHANGE_PLANS_DIR, rebuilt)
                svc.socketio.emit('change_plan_updated', rebuilt)
                return jsonify(success=True, plan=rebuilt)
            except ValueError as exc:
                return jsonify(success=False, error=str(exc)), 400
            except LookupError as exc:
                return jsonify(success=False, error=str(exc)), 404
        try:
            res = cp_lib.delete_plan(svc.CHANGE_PLANS_DIR, plan_id)
            svc.socketio.emit('change_plan_deleted', {'id': plan_id})
            return jsonify(res)
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        except LookupError as exc:
            return jsonify(success=False, error=str(exc)), 404

    @bp.route('/api/change_plans/<plan_id>/execute', methods=['POST'])
    def api_execute_change_plan(plan_id):
        automatic = full_auto_enabled()
        if svc._api_source() == 'MCP' and not automatic:
            return jsonify(
                success=False,
                code='HUMAN_APPROVAL_REQUIRED',
                error='当前为人工审批模式，变更工单须在 Web 工作台审阅并点击「批准并执行」',
            ), 403
        data = request.get_json(silent=True) or {}
        unlock = svc.safety_policy.get('global_read_only') and data.get('unlock_global_readonly') is True
        if svc.safety_policy.get('global_read_only') and not unlock:
            return jsonify(
                success=False,
                code='GLOBAL_READ_ONLY_ACTIVE',
                error='当前处于「全局只读测绘模式」，请先解除只读锁后再批准执行变更工单',
            ), 400
        stage_index = data.get('stage_index')
        if stage_index is not None:
            try:
                stage_index = int(stage_index)
            except (TypeError, ValueError):
                return jsonify(success=False, error='stage_index 无效'), 400
        try:
            res = run_saved_plan(
                plan_id,
                stage_index=stage_index,
                ignore_stage_pauses=automatic,
                unlock=unlock,
            )
            return jsonify(res), (200 if res.get('success') else 400)
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        except LookupError as exc:
            return jsonify(success=False, error=str(exc)), 404

    @bp.route('/api/change_plans/<plan_id>/rollback', methods=['POST'])
    def api_rollback_change_plan(plan_id):
        if svc._api_source() == 'MCP' and not full_auto_enabled():
            return jsonify(
                success=False,
                code='HUMAN_APPROVAL_REQUIRED',
                error='当前为人工审批模式，工单回滚须在 Web 工作台由人工确认触发',
            ), 403
        data = request.get_json(silent=True) or {}
        unlock = svc.safety_policy.get('global_read_only') and data.get('unlock_global_readonly') is True
        if svc.safety_policy.get('global_read_only') and not unlock:
            return jsonify(success=False, code='GLOBAL_READ_ONLY_ACTIVE', error='请先确认解除全网只读再回滚'), 400
        try:
            saved_plan = cp_lib.get_plan(svc.CHANGE_PLANS_DIR, plan_id)
            svc._assert_plan_platform(saved_plan)
            res = cp_lib.rollback_change_plan(
                svc.CHANGE_PLANS_DIR,
                plan_id,
                send_commands_fn=lambda p, cmds, timeout=15, stop_on_error=False, confirm_dangerous=True:
                    svc.send_commands(p, cmds, timeout=timeout, stop_on_error=stop_on_error, confirm_dangerous=confirm_dangerous, source='Rollback'),
                send_config_fn=lambda p, cmds, timeout=15, confirm_dangerous=True:
                    svc.send_config(p, cmds, timeout=timeout, confirm_dangerous=confirm_dangerous, source='Rollback', auto_snapshot=False),
                capture_snapshot_fn=lambda p, label='': svc.capture_snapshot(p, label=label, timeout=25, source='Rollback'),
                emit_fn=lambda ev, payload: svc.socketio.emit(ev, payload),
                before_task_fn=lambda: svc._assert_plan_platform(saved_plan),
                before_start_fn=(lambda: svc.set_global_read_only(False)) if unlock else None,
            )
            return jsonify(res), (200 if res.get('success') else 400)
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        except LookupError as exc:
            return jsonify(success=False, error=str(exc)), 404

    return bp
