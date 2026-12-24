@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem 图标（改了图形重跑这一行）
python make_icon.py

rem 完整版：带 Pillow，可做逐张解码校验
python -m PyInstaller --noconfirm --onefile --windowed --uac-admin ^
  --icon quiddre_fetch.ico ^
  --add-data "quiddre_fetch.ico;." ^
  --add-data "quiddre_fetch_48.png;." ^
  --name "Quiddre-Fetch" quiddre_fetch.py

rem 精简版：剔除 Pillow / numpy，体积压到 11MB 左右
python -m PyInstaller --noconfirm --onefile --windowed --uac-admin ^
  --icon quiddre_fetch.ico ^
  --add-data "quiddre_fetch.ico;." ^
  --add-data "quiddre_fetch_48.png;." ^
  --exclude-module PIL --exclude-module numpy ^
  --name "Quiddre-Fetch-Lite" quiddre_fetch.py

echo 打包完成，exe 在 dist 目录
pause
