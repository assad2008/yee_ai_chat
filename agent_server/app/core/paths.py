"""Filesystem locations inside the application package.

中文说明：包内路径常量，统一以本文件位置为锚点推导，避免依赖启动目录。
"""
from pathlib import Path

# 以本文件为锚点定位包目录，避免依赖进程启动时的当前目录。
APP_DIR = Path(__file__).resolve().parent.parent
# 后台页面与静态资源目录，由 main.py 挂载到 /admin/assets。
WEB_DIR = APP_DIR / "web"
