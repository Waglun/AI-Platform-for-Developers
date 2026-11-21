FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.lock requirements-deploy.lock ./
RUN pip install --no-cache-dir -r requirements-deploy.lock && useradd --uid 10001 --create-home sales
COPY --chown=sales:sales . .
RUN mkdir -p /app/staticfiles && chown sales:sales /app/staticfiles
USER sales
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--threads", "4", "--timeout", "240", "--error-logfile", "-"]
