FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV PORT=5000 \
    SMTP_HOST=0.0.0.0 \
    SMTP_PORT=2525 \
    SMTP_TARGET_HOST=127.0.0.1 \
    SMTP_TARGET_PORT=2525 \
    DATA_DIR=/app/data

EXPOSE 5000 2525
VOLUME ["/app/data"]

CMD ["python", "app.py"]
