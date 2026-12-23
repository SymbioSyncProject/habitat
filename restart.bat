@echo off
title habitat (debug console)
cd /d "%~dp0"
call "%~dp0stop.bat" %*
call "%~dp0start.bat" %*
