# qwen-fastapi

[![Hugging Face model](https://img.shields.io/badge/Hugging%20Face-Qwen2.5--1.5B--Instruct-FFD21E?logo=huggingface&logoColor=FFD21E)](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![Docker image](https://img.shields.io/badge/Docker-ghcr.io-2496ED?logo=docker&logoColor=white)](https://github.com/omkar-shelke25/qwen-fastapi/pkgs/container/qwen-fastapi)
[![Docker image build](https://github.com/omkar-shelke25/qwen-fastapi/actions/workflows/docker.yml/badge.svg?branch=main)](https://github.com/omkar-shelke25/qwen-fastapi/actions/workflows/docker.yml)

A small FastAPI server that downloads [Qwen/Qwen2.5-1.5B-Instruct](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct) and serves it on port 8080. Run it with Docker or [deploy it to Kubernetes](#deploy-to-kubernetes).

## Run

You need Docker, about 5 GB of free disk space and at least 4 GB of free memory. This image runs on CPU; for an NVIDIA GPU, see [Run on a GPU](#run-on-a-gpu).

```bash
docker build -t qwen-fastapi .
docker run -d --name qwen-fastapi -p 127.0.0.1:8080:8080 -v qwen-models:/models qwen-fastapi
```

The first start downloads about 3 GB. The `qwen-models` volume keeps the model for later starts. This can take several minutes, and the log shows no progress while it runs. The server answers only after the log says `Application startup complete`:

```bash
docker logs -f qwen-fastapi                  # wait for "Application startup complete"
docker exec qwen-fastapi du -sh /models      # the size grows to about 3 GB during the download
```

### Run on a GPU

The default image has CPU-only PyTorch, so it runs on the CPU even on a machine with a GPU. Build the GPU image instead. It is about 10 GB and needs an NVIDIA driver that supports CUDA 13.2 and the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html):

```bash
docker build --build-arg TORCH_VARIANT=cu132 -t qwen-fastapi:gpu .
docker run -d --name qwen-fastapi --gpus all -e DEVICE=cuda -p 127.0.0.1:8080:8080 -v qwen-models:/models qwen-fastapi:gpu
curl http://localhost:8080/health      # "device": "cuda" once the model is loaded
```

`DEVICE` chooses where the model runs:

| `DEVICE` | Result |
|---|---|
| `auto` (default) | GPU if one is usable, otherwise CPU |
| `cpu` | Always CPU |
| `cuda` (or `gpu`) | Always GPU; the server stops with an error if none is usable |

### Hugging Face token (optional)

The model is public, so no token is needed. Without one, the log shows a warning about unauthenticated requests; it is not an error. A token gives higher rate limits, but the download is not always faster. Pass it when you start the container:

```bash
export HF_TOKEN=hf_...   # a read token from https://huggingface.co/settings/tokens
docker run -d --name qwen-fastapi -p 127.0.0.1:8080:8080 -v qwen-models:/models -e HF_TOKEN qwen-fastapi
```

`-e HF_TOKEN` without a value copies the variable from your shell. Do not put the token in the Dockerfile or commit it. Anyone who can run `docker inspect` on the host can read it.

### Prebuilt image

GitHub Actions builds the CPU and GPU images (linux/amd64) on every push to `main`, except pushes that change only `k8s/`, and publishes them to GitHub Container Registry as `latest` and `latest-gpu`. To use the CPU image instead of building:

```bash
docker run -d --name qwen-fastapi -p 127.0.0.1:8080:8080 -v qwen-models:/models ghcr.io/omkar-shelke25/qwen-fastapi:latest
```

To use a Hugging Face token, add `-e HF_TOKEN` before the image name, as shown above.

Pushing a tag such as `v1.0.0` also publishes versions `1.0.0` and `1.0.0-gpu`. Pull requests are built but not published.

## Deploy to Kubernetes

The manifests in `k8s/` run the prebuilt image:

| Folder | Contents |
|---|---|
| `k8s/base` | Deployment `qwen-llm-3b` with one replica, Service `qwen-llm` (`ClusterIP`, port 80 to container port 8080) and a 10 GB volume claim `qwen-models` |
| `k8s/cpu` | The base with `DEVICE=cpu` |
| `k8s/gpu` | The base with `DEVICE=cuda`, the `latest-gpu` image and a request for one GPU |

You need a cluster with a default StorageClass and a linux/amd64 node with at least 4 GB of free memory. The GPU version also needs a node with an NVIDIA GPU, a driver that supports CUDA 13.2, the [NVIDIA device plugin](https://github.com/NVIDIA/k8s-device-plugin) and about 15 GB of free disk space for the image.

Create the namespace and the token secret first. The manifests do not include them, and the pod does not start without the secret:

```bash
export HF_TOKEN=hf_...   # a read token from https://huggingface.co/settings/tokens
kubectl create namespace qwen-3b
kubectl -n qwen-3b create secret generic huggingface-secret --from-literal=HF_TOKEN="$HF_TOKEN"
```

Then deploy one version. Apply the other folder later to switch:

```bash
kubectl apply -k k8s/gpu                          # or k8s/cpu
kubectl -n qwen-3b get pods -w                    # wait for READY 1/1
kubectl -n qwen-3b logs -f deploy/qwen-llm-3b     # server log
```

The first start downloads about 3 GB, so the pod can stay at `0/1` for several minutes. The Service sends requests to the pod only after `/health` responds.

The Service is reachable only inside the cluster, at `http://qwen-llm.qwen-3b.svc.cluster.local`. To use it from your machine, forward a port and then follow [Use](#use):

```bash
kubectl -n qwen-3b port-forward svc/qwen-llm 8080:80
```

If the GPU pod stays `Pending`, run `kubectl -n qwen-3b describe pod`. `Insufficient nvidia.com/gpu` means that no node offers a free GPU, often because the device plugin is missing.

### GPU node taints (optional)

A taint keeps other pods off a GPU node. It is not required: without one, `k8s/gpu` works as it is. To add it:

```bash
kubectl taint nodes <node-name> nvidia.com/gpu=present:NoSchedule
```

`k8s/gpu/device.yaml` already has the matching toleration, so the pod can still run there:

```yaml
tolerations:
  - key: nvidia.com/gpu
    operator: Exists
    effect: NoSchedule
```

The toleration only allows the pod on a tainted node. The `nvidia.com/gpu: 1` limit is what makes Kubernetes choose a node with a free GPU.

Do not taint the only node of a cluster: new or restarted pods without the toleration, including system pods such as CoreDNS, can stay `Pending`. The NVIDIA device plugin also needs to tolerate the taint.

To check for taints or remove this one:

```bash
kubectl describe node <node-name> | grep Taints
kubectl taint nodes <node-name> nvidia.com/gpu=present:NoSchedule-
```

### Model storage and updates

The model is stored in the `qwen-models` volume, so later starts do not download it again. The app runs as user 1000, and `fsGroup` gives it write access to the volume. Storage that ignores `fsGroup`, such as some NFS volumes, must already be writable for that user or group.

#### Look at the model files

```bash
kubectl -n qwen-3b exec deploy/qwen-llm-3b -- du -sh /models      # about 3 GB when complete
kubectl -n qwen-3b exec deploy/qwen-llm-3b -- sh -c 'ls -lhL /models/hub/models--Qwen--Qwen2.5-1.5B-Instruct/snapshots/*/'
kubectl -n qwen-3b exec -it deploy/qwen-llm-3b -- bash            # open a shell; needs -it
```

| File | Size | Purpose |
|---|---|---|
| `model.safetensors` | 3.1 GB | Model weights |
| `config.json` | 660 B | Model architecture, such as the number and size of layers |
| `generation_config.json` | 242 B | Default generation settings and stop tokens |
| `tokenizer.json` | 7 MB | Complete tokenizer: turns text into tokens and back |
| `tokenizer_config.json` | 7 KB | Tokenizer settings and the chat template |
| `vocab.json` | 2.8 MB | Token list |
| `merges.txt` | 1.7 MB | Rules for joining characters into tokens |

How a chat request uses them:

1. `tokenizer_config.json` holds the chat template, which joins your messages into one text with markers such as `<|im_start|>user`.
2. `tokenizer.json` splits that text into tokens and gives each one a number, for example `Hello` is 9707. `vocab.json` and `merges.txt` hold the same vocabulary and joining rules in an older format. In them, `Ġ` stands for a space.
3. `config.json` describes the network that the weights fit into: 28 layers (`num_hidden_layers`), 1536 values per token (`hidden_size`) and a context of up to 32768 tokens (`max_position_embeddings`). The app accepts shorter prompts; see `MAX_INPUT_TOKENS` in [Settings](#settings).
4. `model.safetensors` holds about 1.5 billion trained numbers, 2 bytes each. The app loads them into GPU or CPU memory and uses them to predict the next token, again and again.
5. `generation_config.json` sets how each token is picked (`top_p`, `top_k`, `repetition_penalty`) and which tokens end the reply (`eos_token_id`). The `temperature` in a request replaces the one in this file.
6. The tokenizer turns the new tokens back into text, which is the reply.

To read the files, open a shell in the pod and go to their folder:

```bash
kubectl -n qwen-3b exec -it deploy/qwen-llm-3b -- bash
cd /models/hub/models--Qwen--Qwen2.5-1.5B-Instruct/snapshots/*/
ls -lhL
cat config.json                # also generation_config.json and tokenizer_config.json
head -20 merges.txt
head -c 500 vocab.json         # large file; also tokenizer.json
```

`model.safetensors` is binary, so do not use `cat` on it. List its first layers instead:

```bash
python -c "
from safetensors import safe_open
f = safe_open('model.safetensors', 'pt')
names = list(f.keys())
print(len(names), 'tensors')
for n in names[:10]: print(n, f.get_slice(n).get_shape())
"
```

You can also view the files [on Hugging Face](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct/tree/989aa7980e4cf806f80c7fef2b1adb7bc71aa306), at the version that the app uses by default.

Inside `/models/hub/models--Qwen--Qwen2.5-1.5B-Instruct`:

- `snapshots/<commit>/` has the files under their normal names, as links.
- `blobs/` has the content, named by hash. The weights here are another link, to the shared `/models/hub/blobs` folder, so this folder looks only about 11 MB in size.

The manifests use the `latest` and `latest-gpu` tags. To get a newer image, restart the Deployment:

```bash
kubectl -n qwen-3b rollout restart deploy/qwen-llm-3b
```

To remove everything except the namespace and the secret, run `kubectl delete -k k8s/gpu` (or `k8s/cpu`). This also deletes the volume claim and usually the downloaded model.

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
| `DEVICE` | `auto` | `auto`, `cpu` or `cuda`; see [Run on a GPU](#run-on-a-gpu) |
| `HF_TOKEN` | not set | Hugging Face token for downloading the model |
| `MAX_INPUT_TOKENS` | 4096 | Longest accepted prompt |
| `MODEL_REVISION` | pinned commit | Model version to download |
| `MAX_BODY_BYTES` | 262144 | Largest accepted request body |
| `MAX_PENDING_REQUESTS` | 8 | Requests that can run or wait at once |

## Security

The API has no authentication. The command above makes it reachable only from the same machine. Put it behind a proxy with authentication before exposing it to a network.
