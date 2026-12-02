@echo off
rem Rebuilds the clean dataset and this week's reports (steps 3-6). Used by the daily scheduled task.
cd /d "%~dp0"
python scripts\analyze.py >> data\out\run_daily.log 2>&1
