FROM python:3.13-alpine
WORKDIR /app
COPY sync.py web.py index.html ./
ENTRYPOINT ["python3", "/app/web.py"]
