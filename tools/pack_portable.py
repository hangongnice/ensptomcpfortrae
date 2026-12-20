"""Package only the public application and the verified local Python runtime."""
from datetime import datetime
from hashlib import sha256
from pathlib import Path
import json
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = '网络工作台'
APP_FILES = (
    'start.bat', 'build-portable.bat', '使用说明.txt', 'tools/pack_portable.py',
    'app.py', 'console_codec.py', 'serial_recovery.py', 'atlas.py', 'change_plans.py', 'credential_store.py', 'ensp_batch.py',
    'ensp_mcp.py', 'ensp_pro.py', 'launch.py', 'logsetup.py', 'mcp_server.py',
    'network_ops.py', 'onboarding.py', 'pro_config.py', 'pro_workbench.py', 'safety.py',
    'simulators.py', 'vendors.py', 'vrp_session.py', 'routes/__init__.py',
    'routes/datacenter_routes.py', 'routes/device_routes.py', 'routes/pro_routes.py',
    'routes/topology_routes.py', 'templates/index.html', 'templates/icons.html',
    'templates/sidebar.html', 'static/netbench.svg', 'static/network.svg',
    'static/theme-init.js', 'static/socket.io.min.js', 'static/shell.css', 'static/theme.css',
    'static/workbench.css', 'static/terminal.css', 'static/vendor/xterm/xterm.js',
    'static/vendor/xterm/xterm.css', 'static/vendor/xterm/addon-fit.js',
    *(f'static/js/{name}.js' for name in (
        'app', 'batch', 'console-scan', 'core', 'datacenter', 'finder', 'inventory',
        'plan-editor', 'pro', 'records', 'review', 'snapshots', 'terminals', 'topology',
    )),
)


def collect_files(root):
    for name in APP_FILES:
        path = root / name
        if not path.is_file() or path.resolve() != path:
            raise ValueError(f'缺少文件或路径不是本地普通文件 {name}')
        yield path
    runtime = root / 'runtime'
    manifest = runtime / 'manifest.json'
    if runtime.resolve() != runtime or manifest.resolve() != manifest:
        raise ValueError('runtime 不能使用外部链接')
    files = json.loads(manifest.read_text(encoding='utf-8'))
    for required in ('python.exe', 'python314.dll', 'python314._pth', 'python314.zip', 'versions.json'):
        if required not in files:
            raise ValueError(f'缺少运行环境组件 {required}')
    yield manifest
    for name, digest in sorted(files.items()):
        path = (runtime / name).resolve()
        if not path.is_relative_to(runtime) or path.relative_to(runtime).as_posix() != name:
            raise ValueError('运行库清单包含非法路径')
        if sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f'运行环境文件校验失败 {name}')
        yield path


def pack(root=ROOT):
    files = list(collect_files(root))
    dist = root / 'dist'
    dist.mkdir(exist_ok=True)
    now = datetime.now().strftime('%Y%m%d-%H%M%S')
    archive = dist / f'{BUNDLE}-Windows-x64-{now}.zip'
    with ZipFile(archive, 'x', ZIP_DEFLATED, compresslevel=6) as zf:
        for path in files:
            zf.write(path, BUNDLE + '/' + path.relative_to(root).as_posix())
    with ZipFile(archive) as zf:
        bad = zf.testzip()
        if bad:
            raise ValueError(f'压缩包校验失败 {bad}')
    print(f'便携包已生成  {archive}')
    print(f'SHA-256  {sha256(archive.read_bytes()).hexdigest()}')
    return archive


if __name__ == '__main__':
    pack()
