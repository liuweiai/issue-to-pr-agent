ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}
RUN python -m pip install --no-cache-dir pytest==8.4.2
COPY worker.py pytest.ini /opt/issue-agent/
