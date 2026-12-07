@echo off
cd /d "%~dp0"
echo Starting Polymarket Combinatorial Arbitrage Scanner on http://127.0.0.1:8010
python -m uvicorn backend.app:app --host 127.0.0.1 --port 8010 --reload
