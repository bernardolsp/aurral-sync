FROM python:3.13-alpine
WORKDIR /app
COPY vendor/sql.js/ ./vendor/sql.js/
COPY local-disc.js sync.py web.py index.html ./
ENTRYPOINT ["python3", "/app/web.py"]
