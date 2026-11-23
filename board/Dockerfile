FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN python -c "import os, urllib.request; p='/app/static/mermaid.min.js'; os.path.exists(p) or urllib.request.urlretrieve('https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js', p)"
CMD exec gunicorn --bind :$PORT --workers 1 --threads 8 --timeout 60 app:app
