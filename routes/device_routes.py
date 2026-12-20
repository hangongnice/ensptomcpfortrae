"""Flask Blueprint for device connections, commands, inventory, credentials, and execution history."""
from flask import Blueprint, jsonify, request

import ensp_pro


def create_device_blueprint(svc):
    bp = Blueprint('device_routes', __name__)

    @bp.route('/api/devices/scan')
    def api_scan():
        source = request.args.get('source', 'classic')
        if source == 'pro':
            try:
                items = svc.refresh_pro_devices()
            except (ValueError, ensp_pro.ProError, OSError) as exc:
                return jsonify(success=False, error=str(exc)), 400
            svc.socketio.emit('pro_inventory_changed')
            return jsonify(items)
        if source != 'classic':
            return jsonify(success=False, error='设备来源无效'), 400
        start = request.args.get('start', 2000, type=int)
        end = request.args.get('end', 2050, type=int)
        host = request.args.get('host', '127.0.0.1') or '127.0.0.1'
        vendor = request.args.get('vendor', 'vrp') or 'vrp'
        start, end = sorted((start, end))
        start, end = max(1, start), min(65535, end)
        if end - start + 1 > 1000:
            return jsonify({'success': False, 'error': '端口范围不能超过1000'}), 400

        def on_progress(done, total):
            svc.socketio.emit('scan_progress', {'done': done, 'total': total, 'mode': 'range'})

        try:
            result = svc._call_compat(svc.scan_devices, start, end, progress_callback=on_progress, host=host, vendor=vendor)
        except ValueError as e:
            return jsonify({'success': False, 'error': str(e)}), 400
        except RuntimeError as e:
            return jsonify({'success': False, 'error': str(e)}), 429
        svc.socketio.emit('scan_result', result)
        return jsonify(result)

    @bp.route('/api/devices/connect', methods=['POST'])
    def api_connect():
        data = request.get_json(silent=True) or {}
        if 'path' not in data and (type(data.get('port')) is not int or not 1 <= data['port'] <= 65535):
            return jsonify({'success': False, 'error': '端口号无效'}), 400
        result = svc._connect_requested(data)
        svc._emit_result(lambda ev, d: svc.socketio.emit(ev, d), result, 'device_connected', 'device_error')
        return jsonify(result)

    @bp.route('/api/devices/command', methods=['POST'])
    def api_command():
        data = request.get_json(silent=True) or {}
        path = data.get('path')
        command = data.get('command')
        if not isinstance(command, str) or not command.strip():
            return jsonify({'success': False, 'error': '命令不能为空'}), 400
        timeout = svc._clamp_timeout(data.get('timeout'), 10)
        confirm_dangerous = bool(data.get('confirm_dangerous', False))
        result = svc._call_compat(
            svc.send_command, path, command, timeout=timeout,
            confirm_dangerous=confirm_dangerous, source=svc._api_source(),
        )
        svc._emit_result(lambda ev, d: svc.socketio.emit(ev, d), result, 'device_output', 'device_error')
        svc._publish_execution(path, command, result, svc._api_source(), [command])
        return jsonify(result)

    @bp.route('/api/devices/commands', methods=['POST'])
    def api_commands():
        data = request.get_json(silent=True) or {}
        path = data.get('path')
        commands = data.get('commands')
        timeout = svc._clamp_timeout(data.get('timeout'), 10)
        stop_on_error = data.get('stop_on_error', True)
        confirm_dangerous = bool(data.get('confirm_dangerous', False))
        result = svc._call_compat(
            svc.send_commands, path, commands, timeout=timeout, stop_on_error=stop_on_error,
            confirm_dangerous=confirm_dangerous, source=svc._api_source(),
        )
        svc._emit_batch(path, '批量命令', result, commands)
        return jsonify(result)

    @bp.route('/api/devices/config', methods=['POST'])
    def api_config():
        data = request.get_json(silent=True) or {}
        path = data.get('path')
        commands = data.get('commands')
        timeout = svc._clamp_timeout(data.get('timeout'), 10)
        confirm_dangerous = bool(data.get('confirm_dangerous', False))
        result = svc._call_compat(
            svc.send_config, path, commands, timeout=timeout,
            confirm_dangerous=confirm_dangerous, source=svc._api_source(),
        )
        svc._emit_batch(path, '配置命令', result, commands)
        return jsonify(result)

    @bp.route('/api/devices/disconnect', methods=['POST'])
    def api_disconnect():
        data = request.get_json(silent=True) or {}
        path = data.get('path')
        result = svc.disconnect_device(path)
        svc._emit_result(lambda ev, d: svc.socketio.emit(ev, d), result, 'device_disconnected', 'device_error')
        return jsonify(result)

    @bp.route('/api/devices/break', methods=['POST'])
    def api_break():
        data = request.get_json(silent=True) or {}
        path = data.get('path')
        result = svc.send_break(path)
        svc._emit_result(lambda ev, d: svc.socketio.emit(ev, d), result, 'device_output', 'device_error')
        return jsonify(result)

    @bp.route('/api/devices/save', methods=['POST'])
    def api_save():
        data = request.get_json(silent=True) or {}
        path = data.get('path')
        timeout = svc._clamp_timeout(data.get('timeout'), 30)
        result = svc._call_compat(svc.save_device_config, path, timeout=timeout, source=svc._api_source())
        svc._emit_result(lambda ev, d: svc.socketio.emit(ev, d), result, 'device_output', 'device_error')
        svc._publish_execution(path, '保存配置', result, svc._api_source(), ['save'])
        return jsonify(result)

    @bp.route('/api/devices/interactive', methods=['POST'])
    def api_interactive():
        data = request.get_json(silent=True) or {}
        path = data.get('path')
        command = data.get('command')
        interactions = data.get('interactions')
        timeout = svc._clamp_timeout(data.get('timeout'), 30)
        confirm_dangerous = bool(data.get('confirm_dangerous', False))
        result = svc._call_compat(
            svc.send_interactive, path, command, interactions, timeout=timeout,
            confirm_dangerous=confirm_dangerous, source=svc._api_source(),
        )
        svc._emit_result(lambda ev, d: svc.socketio.emit(ev, d), result, 'device_output', 'device_error')
        if isinstance(command, str):
            svc._publish_execution(path, command, result, svc._api_source(), [command])
        return jsonify(result)

    @bp.route('/api/devices')
    def api_get_devices():
        return jsonify(svc.get_connected_devices())

    @bp.route('/api/devices/batch_execute', methods=['POST'])
    def api_batch_execute():
        data = request.get_json(silent=True) or {}
        source = svc._api_source()
        try:
            result = svc.batch_execute_devices(
                data.get('paths'),
                data.get('mode', 'commands'),
                data.get('commands'),
                timeout=data.get('timeout', 10),
                stop_on_error=bool(data.get('stop_on_error', True)),
                auto_save=bool(data.get('auto_save', False)),
                confirm_dangerous=bool(data.get('confirm_dangerous', False)),
                source=source,
            )
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        return jsonify(result)

    @bp.route('/api/devices/rename', methods=['POST'])
    def api_rename():
        data = request.get_json(silent=True) or {}
        path = data.get('path')
        name = data.get('name')
        result = svc.rename_device(path, name)
        if result.get('success'):
            svc.socketio.emit('device_renamed', {'path': path, 'name': result['name']})
        return jsonify(result)

    @bp.route('/api/devices/connect_all', methods=['POST'])
    def api_connect_all():
        source = request.args.get('source', 'classic')
        if source not in ('pro', 'classic'):
            return jsonify(success=False, error='设备来源无效'), 400
        results = svc.connect_source(source)
        if not results:
            return jsonify({'success': True, 'results': [], 'message': '没有可连接的设备'})
        for r in results:
            svc._emit_result(lambda ev, d: svc.socketio.emit(ev, d), r, 'device_connected', 'device_error')
        return jsonify({'success': True, 'results': results})

    @bp.route('/api/devices/disconnect_all', methods=['POST'])
    def api_disconnect_all():
        source = request.args.get('source', 'classic')
        if source not in ('pro', 'classic'):
            return jsonify(success=False, error='设备来源无效'), 400
        paths = svc.source_connections(source)
        results = []
        for path in paths:
            result = svc.disconnect_device(path)
            svc._emit_result(lambda ev, d: svc.socketio.emit(ev, d), result, 'device_disconnected', 'device_error')
            results.append({'path': path, **result})
        return jsonify({'success': True, 'results': results})

    @bp.route('/api/inventory', methods=['GET', 'POST'])
    def api_inventory():
        if request.method == 'GET':
            return jsonify(svc.get_device_inventory())
        try:
            item = svc.register_device(request.get_json(silent=True) or {})
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        except OSError:
            svc.log.exception('设备清单保存失败')
            return jsonify(success=False, error='设备清单保存失败，请检查磁盘空间与权限'), 500
        svc.socketio.emit('inventory_registered', item)
        return jsonify(success=True, **item), 201

    @bp.route('/api/inventory/<path:device_path>', methods=['GET', 'PUT', 'DELETE'])
    def api_inventory_item(device_path):
        if request.method == 'GET':
            try:
                return jsonify(svc.get_registered_device_detail(device_path))
            except LookupError as exc:
                return jsonify(success=False, error=str(exc)), 404
        if request.method == 'PUT':
            try:
                item = svc.update_device(device_path, request.get_json(silent=True) or {})
            except LookupError as exc:
                return jsonify(success=False, error=str(exc)), 404
            except ValueError as exc:
                return jsonify(success=False, error=str(exc)), 400
            except OSError:
                svc.log.exception('设备清单更新失败')
                return jsonify(success=False, error='设备清单保存失败，请检查磁盘空间与权限'), 500
            svc.socketio.emit('inventory_updated', item)
            svc.socketio.emit('device_renamed', {'path': device_path, 'name': item['name']})
            return jsonify(success=True, **item)
        try:
            result = svc.delete_device(device_path)
        except LookupError as exc:
            return jsonify(success=False, error=str(exc)), 404
        except OSError:
            svc.log.exception('设备清单删除失败')
            return jsonify(success=False, error='设备清单保存失败，请检查磁盘空间与权限'), 500
        if result.get('disconnected'):
            svc.socketio.emit('device_disconnected', {'path': device_path})
        svc.socketio.emit('inventory_removed', {'path': device_path})
        return jsonify(result)

    @bp.route('/api/inventory/<path:device_path>/safety', methods=['POST'])
    def api_inventory_safety(device_path):
        try:
            result = svc.update_device_safety(device_path, request.get_json(silent=True) or {})
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        except OSError:
            svc.log.exception('设备安全属性保存失败')
            return jsonify(success=False, error='设备安全属性保存失败，请检查磁盘权限'), 500
        return jsonify(result)

    @bp.route('/api/serial/ports', methods=['GET'])
    def api_serial_ports():
        return jsonify(svc.list_serial_ports())

    @bp.route('/api/ssh/trust', methods=['POST'])
    def api_ssh_trust():
        data = request.get_json(silent=True) or {}
        try:
            result = svc.trust_ssh_host_key(
                data.get('host', ''),
                data.get('port', 22),
                data.get('key_type', ''),
                data.get('public_key_b64', ''),
            )
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        except OSError:
            svc.log.exception('保存 SSH known_hosts 失败')
            return jsonify(success=False, error='保存 SSH 信任密钥失败，请检查磁盘权限'), 500
        return jsonify(result)

    @bp.route('/api/commands/custom', methods=['GET', 'POST'])
    def api_custom_commands():
        if request.method == 'GET':
            return jsonify(svc.list_custom_commands())
        try:
            item = svc.add_custom_command(request.get_json(silent=True) or {})
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        except OSError:
            svc.log.exception('自定义命令保存失败')
            return jsonify(success=False, error='自定义命令保存失败，请检查磁盘权限'), 500
        svc.socketio.emit('custom_commands_updated', svc.list_custom_commands())
        return jsonify(success=True, item=item), 201

    @bp.route('/api/commands/custom/<cmd_id>', methods=['DELETE'])
    def api_delete_custom_command(cmd_id):
        try:
            result = svc.delete_custom_command(cmd_id)
        except LookupError as exc:
            return jsonify(success=False, error=str(exc)), 404
        except OSError:
            svc.log.exception('自定义命令删除失败')
            return jsonify(success=False, error='自定义命令保存失败，请检查磁盘权限'), 500
        svc.socketio.emit('custom_commands_updated', svc.list_custom_commands())
        return jsonify(result)

    @bp.route('/api/credentials', methods=['GET', 'POST', 'DELETE'])
    def api_credentials():
        if request.method == 'GET':
            return jsonify(svc.get_credentials_info())
        if request.method == 'DELETE':
            key = request.args.get('key')
            if not key and request.is_json:
                key = (request.get_json(silent=True) or {}).get('key')
            try:
                result = svc.remove_credential(key)
            except LookupError as exc:
                return jsonify(success=False, error=str(exc)), 404
            except ValueError as exc:
                return jsonify(success=False, error=str(exc)), 400
            except OSError:
                svc.log.exception('凭据删除失败')
                return jsonify(success=False, error='凭据保存失败，请检查磁盘权限'), 500
            return jsonify(result)
        try:
            result = svc.upsert_credential(request.get_json(silent=True) or {})
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        except OSError:
            svc.log.exception('凭据保存失败')
            return jsonify(success=False, error='凭据保存失败，请检查磁盘权限'), 500
        return jsonify(result)

    @bp.route('/api/credentials/migrate', methods=['POST'])
    def api_credentials_migrate():
        try:
            result = svc.migrate_credentials_store()
        except FileNotFoundError as exc:
            return jsonify(success=False, error=str(exc)), 404
        except FileExistsError as exc:
            return jsonify(success=False, error=str(exc)), 409
        except (ValueError, RuntimeError, OSError) as exc:
            return jsonify(success=False, error=str(exc)), 400
        return jsonify(result)

    @bp.route('/api/credentials/<path:cred_key>', methods=['DELETE'])
    def api_delete_credential(cred_key):
        try:
            result = svc.remove_credential(cred_key)
        except LookupError as exc:
            return jsonify(success=False, error=str(exc)), 404
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        except OSError:
            svc.log.exception('凭据删除失败')
            return jsonify(success=False, error='凭据保存失败，请检查磁盘权限'), 500
        return jsonify(result)

    @bp.route('/api/executions')
    def api_executions():
        with svc._lock:
            return jsonify(list(svc.execution_history))

    return bp
