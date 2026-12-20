"""Flask Blueprint for topology files, live discovery, telemetry, trace/ping simulation, and simulator importers."""
import json

from flask import Blueprint, jsonify, request

import simulators as sim_lib


def create_topology_blueprint(svc):
    bp = Blueprint('topology_routes', __name__)

    @bp.route('/api/simulators/presets', methods=['GET'])
    def api_simulator_presets():
        return jsonify(success=True, presets=sim_lib.SCAN_PRESETS)

    @bp.route('/api/simulators/import', methods=['POST'])
    def api_simulator_import():
        try:
            result = svc.import_simulator_lab(request.get_json(silent=True) or {})
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        except Exception as exc:
            svc.log.warning('模拟器拓扑导入失败: %s', exc)
            return jsonify(success=False, error=f'连接模拟器失败：{exc}'), 502
        return jsonify(result)

    @bp.route('/api/topology', methods=['GET'])
    def api_get_topology():
        source = request.args.get('source', 'classic')
        if source == 'pro':
            with svc.pro.lock:
                return jsonify(svc.pro.topology())
        if source != 'classic':
            return jsonify(success=False, error='拓扑来源无效'), 400
        return jsonify(svc.get_topology())

    @bp.route('/api/topology', methods=['POST'])
    def api_save_topology():
        data = request.get_json(silent=True)
        result = svc.save_topology(data)
        if result.get('success'):
            svc.socketio.emit('topology_updated', svc.get_topology())
        return jsonify(result), (
            200 if result.get('success')
            else 500 if result.get('code') == 'PERSISTENCE_FAILED'
            else 400
        )

    @bp.route('/api/topology/file', methods=['POST'])
    def api_upload_topology_file():
        if 'file' not in request.files:
            return jsonify({'success': False, 'error': 'No file provided'}), 400
        file = request.files['file']
        if file.filename == '':
            return jsonify({'success': False, 'error': 'No file selected'}), 400
        try:
            content = file.read()
            renamed_map = {}
            if file.filename.lower().endswith('.json'):
                data = json.loads(content.decode('utf-8'))
                if isinstance(data, dict):
                    data.setdefault('filename', file.filename)
            elif file.filename.lower().endswith('.topo'):
                text = svc._decode_topo_bytes(content)
                data = {'filename': file.filename, 'content': text}
                parsed = svc._parse_topo_content(text)
                if parsed:
                    data.update(parsed)
                else:
                    data['parse_error'] = 'topo XML 解析失败，仅保存原文'
            else:
                data = {'filename': file.filename, 'content': svc._decode_topo_bytes(content)}
            result = svc.save_topology(data)
            if not result.get('success'):
                return jsonify(result), (500 if result.get('code') == 'PERSISTENCE_FAILED' else 400)
            svc.socketio.emit('topology_updated', svc.get_topology())
            topo_devices = data.get('devices')
            if topo_devices:
                try:
                    renamed_map = svc._apply_topo_names(topo_devices)
                except OSError:
                    return jsonify(
                        success=False, code='PARTIAL_SAVE',
                        error='拓扑已保存，但设备名称保存失败，请检查磁盘后重新上传',
                    ), 500
            result['auto_named'] = len(renamed_map)
            for path, name in renamed_map.items():
                svc.socketio.emit('device_renamed', {'path': path, 'name': name})
            return jsonify(result)
        except (ValueError, UnicodeError):
            return jsonify({'success': False, 'error': '拓扑文件格式无效'}), 400
        except Exception:
            svc.log.exception('拓扑上传失败')
            return jsonify({'success': False, 'error': '拓扑上传失败，请查看服务日志'}), 500

    @bp.route('/api/topology/discover', methods=['POST'])
    def api_topology_discover():
        data = request.get_json(silent=True) or {}
        timeout = svc._clamp_timeout(data.get('timeout'), 12)
        result = svc.discover_network_topology(timeout=timeout)
        return jsonify(result), (200 if result.get('success') else 400)

    @bp.route('/api/topology/telemetry', methods=['GET', 'POST'])
    def api_topology_telemetry():
        if request.method == 'GET':
            with svc._lock:
                return jsonify(success=True, devices=dict(svc.latest_telemetry))
        data = request.get_json(silent=True) or {}
        timeout = svc._clamp_timeout(data.get('timeout'), 12)
        result = svc.collect_network_telemetry(paths=data.get('paths'), timeout=timeout)
        return jsonify(result), (200 if result.get('success') else 400)

    @bp.route('/api/topology/trace', methods=['POST'])
    def api_topology_trace():
        data = request.get_json(silent=True) or {}
        try:
            result = svc.trace_topology_path(
                data.get('source_path', ''),
                target_ip=data.get('target_ip'),
                target_path=data.get('target_path'),
                timeout=svc._clamp_timeout(data.get('timeout'), 25),
            )
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        return jsonify(result), (200 if result.get('success') else 400)

    @bp.route('/api/topology/ping', methods=['POST'])
    def api_topology_ping():
        data = request.get_json(silent=True) or {}
        try:
            result = svc.ping_topology_target(
                data.get('source_path', ''),
                target_ip=data.get('target_ip'),
                target_path=data.get('target_path'),
                count=data.get('count', 4),
                timeout=svc._clamp_timeout(data.get('timeout'), 20),
            )
        except ValueError as exc:
            return jsonify(success=False, error=str(exc)), 400
        return jsonify(result), (200 if result.get('success') else 400)

    @bp.route('/api/topology/link_state', methods=['POST'])
    def api_topology_link_state():
        data = request.get_json(silent=True) or {}
        result = svc.set_topology_link_state(
            data.get('path', ''),
            data.get('interface', ''),
            admin_up=bool(data.get('admin_up', False)),
            confirm_dangerous=bool(data.get('confirm_dangerous', False)),
            timeout=svc._clamp_timeout(data.get('timeout'), 15),
            source=svc._api_source(),
        )
        return jsonify(result), (200 if result.get('success') else 400)

    @bp.route('/api/topology/scan', methods=['POST'])
    def api_scan_topology():
        ports = list(dict.fromkeys(
            item['port'] for item in svc._topology_console_devices(svc.get_topology().get('devices'))
        ))
        if not ports:
            return jsonify(success=False, error='当前拓扑没有可扫描的本机控制台端口，请按端口扫描。'), 422
        if len(ports) > 1000:
            return jsonify(success=False, error='拓扑控制台端口数不能超过 1000 个'), 400
        if not svc._scan_lock.acquire(blocking=False):
            return jsonify(success=False, error='已有扫描任务正在运行，请稍后重试'), 429
        try:
            def on_progress(done, total):
                svc.socketio.emit('scan_progress', {'done': done, 'total': total, 'mode': 'topology'})

            found = svc._probe_ports(ports, on_progress)
            inventory_scan = svc._remember_scanned(found, merge=True)
            results = svc.connect_all_devices(ports=[item['port'] for item in found], retry_wait=None)
            for result in results:
                if result['success']:
                    svc.socketio.emit('device_connected', svc._payload(result))
            with svc._lock:
                ready = [
                    f'127.0.0.1:{port}' for port in ports
                    if isinstance(svc.devices.get(f'127.0.0.1:{port}'), svc.TelnetConnection)
                ]
            svc.socketio.emit('scan_result', inventory_scan)
            return jsonify(success=True, port_count=len(ports), found_count=len(found), ready=ready)
        finally:
            svc._scan_lock.release()

    return bp
