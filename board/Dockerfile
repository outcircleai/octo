# Build from repo root: docker build -f board/Dockerfile .
FROM python:3.12-slim
WORKDIR /app
COPY board/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY core/octo_policy.py core/octo_store.py core/octo_goals.py /app/core/
COPY board/ /app/
CMD exec gunicorn --bind :$PORT --workers 1 --threads 8 --timeout 60 app:app
