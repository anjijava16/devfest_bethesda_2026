FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY app ./app
COPY knowledge ./knowledge
COPY evals ./evals
COPY scripts ./scripts
# uploads land here; created before the volume mounts so the agent user owns it
RUN useradd -m agent && mkdir -p /srv/data/uploads && chown -R agent /srv
USER agent
EXPOSE 8000
# One image, ten roles. Default: the API + coordinator. Others: python -m app.serve <service>
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
