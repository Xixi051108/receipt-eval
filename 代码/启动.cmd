@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "..\.venv\Scripts\python.exe" (
  "..\.venv\Scripts\python.exe" -m streamlit run app.py
) else (
  echo 请先按 README.md 安装依赖，再运行 python -m streamlit run app.py
  pause
)
