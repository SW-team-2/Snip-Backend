FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --create-home --uid 10003 agent

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY snip_ops_agent ./snip_ops_agent

USER agent
EXPOSE 8000
CMD ["python", "-m", "snip_ops_agent.app"]
