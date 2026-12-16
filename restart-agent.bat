@echo off
rem Controls the MacBridge agent on the Mac over SSH (asks for the Mac password).
rem   restart-agent.bat            restart the agent
rem   restart-agent.bat status     also: start, stop, log, code
rem Change the two lines below if the Mac user, address or folder changes.
set MAC=markryan@10.0.0.246
set DIR=~/Documents/GitHub/macbridge
set CMD=%1
if "%CMD%"=="" set CMD=restart
ssh %MAC% "%DIR%/macbridge-service.command %CMD%"
pause
