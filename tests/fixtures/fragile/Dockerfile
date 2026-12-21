FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py secrets.env ./
# One worker: when two workers both fail at import, the gunicorn master sometimes hangs
# instead of exiting (about 1 start in 5), which made missing-config flaky.
CMD ["gunicorn", "-w", "1", "--threads", "8", "-b", "0.0.0.0:8000", "app:app"]
