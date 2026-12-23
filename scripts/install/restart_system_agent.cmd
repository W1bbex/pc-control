@echo off
echo Перезапуск PC Control System Agent...
set "PC_RESTART_PS1=%~dp0restart_system_agent.ps1"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$p = $env:PC_RESTART_PS1.Replace('''', ''''''); Start-Process powershell -Verb RunAs -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('\"' + $p + '\"'))"
echo Запрос UAC отправлен. Нажмите Да в окне подтверждения Windows.
