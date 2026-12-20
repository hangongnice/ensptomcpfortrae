"""共享日志初始化：app.py 与 mcp_server.py 各写一个文件，避免轮转竞争。

- 目录由本文件位置推导为项目下 logs/（不能用 cwd：mcp_server.py 由 AI 客户端
  拉起，工作目录不保证是项目目录）
- console 输出一律走 stderr：mcp_server.py 的 stdout 是 MCP 协议通道
- 级别由环境变量 ENSP_LOG_LEVEL 控制，默认 INFO
"""
import logging
import os
import sys
from logging.handlers import RotatingFileHandler

_LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs')


def setup_logging(name: str, filename: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:  # 重复调用（测试反复 import）不叠加 handler
        return logger
    logger.setLevel(os.environ.get('ENSP_LOG_LEVEL', 'INFO').upper())
    os.makedirs(_LOG_DIR, exist_ok=True)
    fmt = logging.Formatter('%(asctime)s %(levelname)s [%(name)s] %(message)s')
    file_handler = RotatingFileHandler(os.path.join(_LOG_DIR, filename),
                                       maxBytes=2 * 1024 * 1024, backupCount=5,
                                       encoding='utf-8')
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)
    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(fmt)
    logger.addHandler(console)
    return logger
