FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY app ./app
COPY knowledge ./knowledge
COPY evals ./evals
RUN useradd -m agent && chown -R agent /srv
USER agent
EXPOSE 8000
# One image, nine roles. Default: the API + coordinator. Others: python -m app.serve <service>
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
