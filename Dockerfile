FROM python:3.12-slim

WORKDIR /srv
ENV HF_HOME=/models PYTHONUNBUFFERED=1

# cpu keeps the image small. For NVIDIA GPUs: docker build --build-arg TORCH_VARIANT=cu132 .
ARG TORCH_VARIANT=cpu
RUN pip install --no-cache-dir torch==2.16.0 --index-url https://download.pytorch.org/whl/${TORCH_VARIANT}
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN useradd --create-home app && mkdir /models && chown app:app /models
COPY app ./app
USER app

VOLUME /models
EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
