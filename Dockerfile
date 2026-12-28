FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Cloud Run tells the app which port to use in $PORT (8080 by default).
CMD exec uvicorn chat_app:app --host 0.0.0.0 --port ${PORT:-8080}
