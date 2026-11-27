FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir mistral-vibe==3.1.4 websockets==16.0
COPY native_rpc.py backend.py ./
ENV MODEL_CLI_HOST=0.0.0.0 MODEL_CLI_PORT=3431 MODEL_CLI_STATE=/var/lib/model-cli MODEL_CLI_EXECUTABLE=/usr/local/bin/vibe-app-server
VOLUME /var/lib/model-cli
EXPOSE 3431
CMD ["python", "backend.py"]
