@echo off
setlocal
set "PYTHON=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=%~dp0..\.venv-build\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Compila primeiro a rama codex/auto-update.
    pause
    exit /b 1
)
if not "%~1"=="" (
    set "SCENARIO=%~1"
    goto run
)
echo PokeTokenBar - PROBA ILLADA DE ACTUALIZACIONS
echo Pecha a instancia de proba anterior antes de escoller outro escenario.
echo.
echo 1. Actualizacion correcta
echo 2. Descarga con SHA-256 incorrecto
echo 3. Descarga de tamano incorrecto
echo 4. Fallo de instalacion antes da substitucion
echo 5. Fallo de arranque da nova version
echo 6. Interrupcion despois de mover a version anterior
echo 7. Interrupcion despois de instalar a version nova
echo 8. Interrupcion antes da confirmacion de arranque
echo 9. Recuperar unha actualizacion interrompida
choice /c 123456789 /n /m "Escenario: "
if errorlevel 9 (set "SCENARIO=recover" & goto run)
if errorlevel 8 (set "SCENARIO=interrupt-before-confirm" & goto run)
if errorlevel 7 (set "SCENARIO=interrupt-after-new" & goto run)
if errorlevel 6 (set "SCENARIO=interrupt-after-old" & goto run)
if errorlevel 5 (set "SCENARIO=fail-startup" & goto run)
if errorlevel 4 (set "SCENARIO=fail-before-swap" & goto run)
if errorlevel 3 (set "SCENARIO=bad-size" & goto run)
if errorlevel 2 (set "SCENARIO=bad-hash" & goto run)
set "SCENARIO=success"
:run
"%PYTHON%" "%~dp0update_test_profile.py" "%SCENARIO%"
if errorlevel 1 pause
