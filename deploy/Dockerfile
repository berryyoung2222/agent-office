FROM python:3.11-slim

WORKDIR /app
COPY hub/office_hub.py /app/office_hub.py
COPY config.example.json /app/config.example.json

ENV OFFICE_HOST=0.0.0.0 \
    OFFICE_PORT=18700 \
    OFFICE_DATA_DIR=/data

VOLUME ["/data"]
EXPOSE 18700

CMD ["python3", "/app/office_hub.py"]
