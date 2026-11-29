FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv

COPY requirements.txt requirements-decision.txt ./
RUN pip install --no-cache-dir -r requirements.txt
ARG INSTALL_DECISION=0
RUN if [ "$INSTALL_DECISION" = "1" ]; then pip install --no-cache-dir -r requirements-decision.txt; fi

COPY . .
RUN mkdir -p /data/media /data/private

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
