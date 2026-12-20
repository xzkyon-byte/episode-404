@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动 Python 版短剧下载器...
echo 打开 http://localhost:8787/
python run.py
if errorlevel 1 (
  echo.
  echo 启动失败：请确认已安装 Python 3.9+ 并加入 PATH
  pause
)
