FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    QC_DB_PATH=/data/qc.sqlite3

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY qc ./qc
COPY samples ./samples
COPY wsgi.py ./

RUN mkdir -p /data && useradd -r -u 10001 qcuser && chown -R qcuser /data /app
USER qcuser

EXPOSE 5000
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "2", "--timeout", "60", "wsgi:app"]
