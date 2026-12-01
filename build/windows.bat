@echo off
REM Build do minidm p/ Windows (CI): deps + PyInstaller onefile.
REM Saida esperada: dist\minidm.exe (arquivo unico, sem _internal).
setlocal
python -m pip install --upgrade pip
if errorlevel 1 exit /b 1
python -m pip install -r packaging\requirements.txt
if errorlevel 1 exit /b 1
python -m PyInstaller packaging\minidm.spec --noconfirm
exit /b %errorlevel%
