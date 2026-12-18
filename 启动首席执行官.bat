@echo off
rem 小河狸首席执行官 启动器：双击运行。
rem 首选自带 venv（避免系统 Python 缺依赖导致闪退）；本机没有该环境时回退 PATH 里的 pythonw。
setlocal
set "WORKBUDDY_PYW=C:\Users\Administrator\.workbuddy\binaries\python\envs\default\Scripts\pythonw.exe"
if exist "%WORKBUDDY_PYW%" (
  start "" "%WORKBUDDY_PYW%" "%~dp0desktop_launcher.py"
  exit /b
)
for /f "delims=" %%P in ('where pythonw 2^>nul') do (
  start "" "%%P" "%~dp0desktop_launcher.py"
  exit /b
)
echo 未找到 Python（pythonw）。请先安装 Python 3.11+ 或检查 PATH。& pause
