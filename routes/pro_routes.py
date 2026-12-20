"""Flask Blueprint for eNSP Pro platform configuration, health tests, and sandbox transfer."""
import io
from pathlib import Path

from flask import Blueprint, jsonify, request, send_file

import pro_config


def create_pro_blueprint(svc):
    bp = Blueprint('pro_routes', __name__)

    @bp.route('/api/pro/config', methods=['GET', 'POST'])
    def api_pro_config():
        with svc.pro.lock:
            if request.method == 'POST':
                try:
                    changed = svc.pro.configure(request.get_json(silent=True))
                except ValueError as exc:
                    return jsonify(success=False, error=str(exc)), 400
                if changed:
                    with svc._lock:
                        svc.scanned_devices_ref = [
                            d for d in svc.scanned_devices_ref if d.get('source') != 'pro'
                        ]
                        paths = [path for path in svc.devices if path.startswith('pro:')]
                    for path in paths:
                        svc.disconnect_device(path)
                        svc.socketio.emit('device_disconnected', {'path': path, 'reason': 'pro_config_changed'})
                    svc.pro.close()
                    svc.socketio.emit('pro_inventory_changed', {'reset': True})
            return jsonify(success=True, pro=svc.pro.config_view())

    @bp.route('/api/pro/test', methods=['POST'])
    def api_pro_test():
        with svc.pro.lock:
            platform = svc.pro.client()
            platform.login(force=True)
            sandbox = svc.pro.current_sandbox()
            return jsonify(
                success=True,
                sandbox_id=sandbox,
                name=platform.sandbox_label(sandbox) if sandbox is not None else None,
            )

    @bp.route('/api/pro/sandbox')
    def api_pro_sandbox_info():
        with svc.pro.lock:
            sandbox = svc.pro.current_sandbox()
            return jsonify(
                success=True,
                sandbox_id=sandbox,
                pinned=pro_config.get_pro()['sandbox_id'],
                name=svc.pro.client().sandbox_label(sandbox) if sandbox is not None else None,
            )

    @bp.route('/api/pro/sandbox/export')
    def api_pro_export():
        with svc.pro.lock:
            sandbox = svc.pro.current_sandbox()
            if sandbox is None:
                return jsonify(success=False, error='当前没有可导出的沙箱'), 400
            content, name = svc.pro.client().export_sandbox(sandbox)
        return send_file(
            io.BytesIO(content),
            mimetype='application/zip',
            as_attachment=True,
            download_name=Path(name).name,
        )

    @bp.route('/api/pro/sandbox/import', methods=['POST'])
    def api_pro_import():
        # Multipart framing has its own allowance; the limit applies to the ZIP itself.
        limit = 10 * 1024 * 1024
        request.max_content_length = limit + 128 * 1024
        upload = request.files.get('file')
        if not upload or not upload.filename.lower().endswith('.zip'):
            return jsonify(success=False, error='请选择沙箱 ZIP 文件'), 400
        content = upload.read(limit + 1)
        if len(content) > limit:
            return jsonify(success=False, error='沙箱 ZIP 超过 10 MiB'), 413
        if not content:
            return jsonify(success=False, error='沙箱 ZIP 为空'), 400
        with svc.pro.lock:
            if svc.safety_policy.get('global_read_only'):
                return jsonify(success=False, error='全局只读模式已开启'), 403
            platform = svc.pro.client()
            platform.import_sandbox(content, Path(upload.filename).name, project_id=platform.default_project_id())
        return jsonify(success=True, message='已新建沙箱，可刷新设备')

    return bp
