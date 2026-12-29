FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN groupadd --system --gid 10001 scanner \
    && useradd --system --uid 10001 --gid scanner --home-dir /data scanner \
    && mkdir -p /app /data \
    && chown scanner:scanner /data

WORKDIR /app
RUN python -m pip install --no-cache-dir 'psycopg[binary]>=3.2,<4' 'websockets>=16,<17'
COPY scanner.py profit_potential.py dev_tracker.py developer_followup.py whale_tracker.py smart_money.py continuous_scanner.py paper_tracker.py entry_guard.py auto_strategy.py auto_paper.py launch_probe.py momentum.py runtime_health.py recovery_paper.py daily_report.py live_coin_tracker.py shadow_entry_profiles.py shadow_exit_profiles.py /app/

USER scanner
WORKDIR /data
CMD ["python", "/app/continuous_scanner.py", "--interval", "30"]


