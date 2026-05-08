@echo off
echo Starting AI Email Automation Agent...

echo Starting FastAPI Backend...
start cmd /k "python -m uvicorn app.main:app --reload"

echo Starting Streamlit Frontend...
timeout /t 3 /nobreak > nul
start cmd /k "python -m streamlit run app.py --browser.gatherUsageStats=false"

echo Both services have been started in new windows!
