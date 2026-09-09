@echo off
cd /d C:\Users\victor\Desktop\Projects\world
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 >> runtime.log 2>&1