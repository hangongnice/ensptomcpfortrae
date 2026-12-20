"""Start the local workbench and open it only after its HTTP service is ready."""

import http.client
import json
import logging
import os
import socket
import threading
import time
import webbrowser

from app import WORKBENCH_ID, _ACCESS_TOKEN, _local_host, app, socketio


def response(host, port, path, headers=None):
    connection = http.client.HTTPConnection(host, port, timeout=0.5)
    try:
        connection.request('GET', path, headers=headers or {})
        reply = connection.getresponse()
        return reply.status, reply.read(4096)
    except (OSError, http.client.HTTPException):
        return None, b''
    finally:
        connection.close()


def workbench_ready(host, port):
    status, body = response(host, port, '/api/health')
    if status != 200:
        return False
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        return False
    if not isinstance(data, dict) or data.get('workbench_id') != WORKBENCH_ID:
        return False
    status, _ = response(host, port, '/api/devices', {'X-ENSP-Token': _ACCESS_TOKEN})
    return status == 200


def open_workbench(url):
    try:
        if webbrowser.open(url + '/#token=' + _ACCESS_TOKEN):
            return
    except (OSError, webbrowser.Error):
        pass
    print(f'未能打开浏览器，请访问 {url}', flush=True)


def open_when_ready(host, port, url):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if workbench_ready(host, port):
            open_workbench(url)
            return
        time.sleep(0.15)
    print(f'未能确认工作台已就绪，请查看本窗口日志。地址：{url}', flush=True)


def main():
    host = os.environ.get('ENSPSRV_HOST', '127.0.0.1')
    port_text = os.environ.get('ENSPSRV_PORT', '5000')
    if not _local_host(host) or not port_text.isascii() or not port_text.isdecimal() or len(port_text) > 5:
        raise SystemExit('ENSPSRV_HOST 须为本机回环地址，ENSPSRV_PORT 须为 1 至 65535。')
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise SystemExit('ENSPSRV_PORT 须为 1 至 65535。')
    url_host = f'[{host}]' if ':' in host else host
    url = f'http://{url_host}:{port}'
    try:
        with socket.create_connection((host, port), timeout=0.5):
            listening = True
    except OSError:
        listening = False

    if listening:
        if not workbench_ready(host, port):
            raise SystemExit(f'{url} 已被占用，或正在运行的工作台无法验证。请核对端口或关闭旧版窗口。')
        print(f'工作台已在运行，正在打开 {url}', flush=True)
        if os.environ.get('ENSP_NO_BROWSER') != '1':
            open_workbench(url)
        return

    print(f'正在启动工作台 {url}  ·  Ctrl+C 停止服务', flush=True)
    logging.getLogger('werkzeug').setLevel(logging.WARNING)
    if os.environ.get('ENSP_NO_BROWSER') != '1':
        threading.Thread(target=open_when_ready, args=(host, port, url), daemon=True).start()
    socketio.run(app, host=host, port=port, allow_unsafe_werkzeug=True)


if __name__ == '__main__':
    main()
