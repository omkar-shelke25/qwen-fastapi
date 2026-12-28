# qwen-fastapi

[![Hugging Face model](https://img.shields.io/badge/Hugging%20Face-Qwen2.5--1.5B--Instruct-FFD21E?logo=huggingface&logoColor=FFD21E)](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![Docker image](https://img.shields.io/badge/Docker-ghcr.io-2496ED?logo=docker&logoColor=white)](https://github.com/omkar-shelke25/qwen-fastapi/pkgs/container/qwen-fastapi)
[![Docker image build](https://github.com/omkar-shelke25/qwen-fastapi/actions/workflows/docker.yml/badge.svg?branch=main)](https://github.com/omkar-shelke25/qwen-fastapi/actions/workflows/docker.yml)

A small FastAPI server that downloads [Qwen/Qwen2.5-1.5B-Instruct](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct) and serves it on port 8080. Run it with Docker or [deploy it to Kubernetes](#deploy-to-kubernetes).

## Run

You need Docker, about 5 GB of free disk space and at least 4 GB of free memory. The image runs on CPU; no GPU is needed.

```bash
docker build -t qwen-fastapi .
docker run -d --name qwen-fastapi -p 127.0.0.1:8080:8080 -v qwen-models:/models qwen-fastapi
```

The first start downloads about 3 GB. The `qwen-models` volume keeps the model for later starts. This can take several minutes, and the log shows no progress while it runs. The server answers only after the log says `Application startup complete`:

```bash
docker logs -f qwen-fastapi                  # wait for "Application startup complete"
docker exec qwen-fastapi du -sh /models      # the size grows to about 3 GB during the download
```

### Hugging Face token (optional)

The model is public, so no token is needed. Without one, the log shows a warning about unauthenticated requests; it is not an error. A token gives higher rate limits, but the download is not always faster. Pass it when you start the container:

```bash
export HF_TOKEN=hf_...   # a read token from https://huggingface.co/settings/tokens
docker run -d --name qwen-fastapi -p 127.0.0.1:8080:8080 -v qwen-models:/models -e HF_TOKEN qwen-fastapi
```

`-e HF_TOKEN` without a value copies the variable from your shell. Do not put the token in the Dockerfile or commit it. Anyone who can run `docker inspect` on the host can read it.

### Prebuilt image

GitHub Actions builds the image (linux/amd64) on every push to `main`, except pushes that change only `k8s/`, and publishes it to GitHub Container Registry. To use it instead of building:

```bash
docker run -d --name qwen-fastapi -p 127.0.0.1:8080:8080 -v qwen-models:/models ghcr.io/omkar-shelke25/qwen-fastapi:latest
```

To use a Hugging Face token, add `-e HF_TOKEN` before the image name, as shown above.

Pushing a tag such as `v1.0.0` also publishes version `1.0.0`. Pull requests are built but not published.

## Deploy to Kubernetes

The manifests in `k8s/` run the prebuilt image:

| File | Creates |
|---|---|
| `k8s/deployment.yaml` | Deployment `qwen-llm-3b` with one replica |
| `k8s/service.yaml` | Service `qwen-llm` (`ClusterIP`), port 80 to container port 8080 |

You need a cluster with a linux/amd64 node that has about 5 GB of free disk space and at least 4 GB of free memory.

Create the namespace and the token secret first. The manifests do not include them, and the pod does not start without the secret:

```bash
export HF_TOKEN=hf_...   # a read token from https://huggingface.co/settings/tokens
kubectl create namespace qwen-3b
kubectl -n qwen-3b create secret generic huggingface-secret --from-literal=HF_TOKEN="$HF_TOKEN"
```

Then deploy:

```bash
kubectl apply -f k8s/
kubectl -n qwen-3b get pods -w                    # wait for READY 1/1
kubectl -n qwen-3b logs -f deploy/qwen-llm-3b     # server log
```

The first start downloads about 3 GB, so the pod can stay at `0/1` for several minutes. The Service sends requests to the pod only after `/health` responds.

The Service is reachable only inside the cluster, at `http://qwen-llm.qwen-3b.svc.cluster.local`. To use it from your machine, forward a port and then follow [Use](#use):

```bash
kubectl -n qwen-3b port-forward svc/qwen-llm 8080:80
```

The model is stored in `/qwen-data` on the node, so later starts on the same node do not download it again. A pod on another node downloads its own copy.

The manifest uses the `latest` tag. To get a newer image, restart the Deployment:

```bash
kubectl -n qwen-3b rollout restart deploy/qwen-llm-3b
```

To remove the Deployment and Service, run `kubectl delete -f k8s/`. This keeps the namespace, the secret and the model files on the node.

Despite the names `qwen-llm-3b` and `qwen-3b`, the app serves the 1.5B model.

## Use

```bash
curl http://localhost:8080/chat \
  -H 'Content-Type: application/json' \
  -d '{"messages": [{"role": "user", "content": "What is Kubernetes?"}]}'
```

| Endpoint | Purpose |
|---|---|
| `POST /chat` | Send messages and get a reply |
| `GET /health` | Check that the model is loaded |
| `GET /docs` | Try the API in a browser |

`POST /chat` fields:

| Field | Default | Notes |
|---|---|---|
| `messages` | required | List of `role` (`system`, `user`, `assistant`) and `content` |
| `max_tokens` | 256 | 1 to 2048 |
| `temperature` | 0.7 | 0 to 2; below 0.01 always picks the most likely token |
| `stream` | false | true sends the reply as it is generated |

### Streaming

```bash
curl -N http://localhost:8080/chat \
  -H 'Content-Type: application/json' \
  -d '{"messages": [{"role": "user", "content": "What is Kubernetes?"}], "stream": true}'
```

The reply arrives as server-sent events. Each `data:` line holds JSON with a piece of `text`. The last one holds `finish_reason` and the token counts, or `error` if generation failed. Generation stops if the client disconnects.

### Good to know

The server keeps no history, so send earlier messages again to continue a conversation. It generates one reply at a time; other requests wait. When too many are waiting, it answers with status 503; try again later. Control tokens such as `<|im_start|>` in messages are treated as plain text.

## Settings

| Environment variable | Default | Purpose |
|---|---|---|
| `HF_TOKEN` | not set | Hugging Face token for downloading the model |
| `MAX_INPUT_TOKENS` | 4096 | Longest accepted prompt |
| `MODEL_REVISION` | pinned commit | Model version to download |
| `MAX_BODY_BYTES` | 262144 | Largest accepted request body |
| `MAX_PENDING_REQUESTS` | 8 | Requests that can run or wait at once |

## Security

The API has no authentication. The command above makes it reachable only from the same machine. Put it behind a proxy with authentication before exposing it to a network.
