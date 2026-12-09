FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1

ARG TORCH_INDEX=https://download.pytorch.org/whl/cpu
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 YOLO_CONFIG_DIR=/tmp/yolo-config
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN python -m pip install --no-cache-dir --index-url "$TORCH_INDEX" torch==2.14.1 torchvision==0.29.1 \
    && python -m pip install --no-cache-dir -r requirements.txt

RUN groupadd --gid 10001 ppe && useradd --uid 10001 --gid ppe --no-create-home ppe \
    && mkdir -p /app/data /tmp/yolo-config && chown ppe:ppe /app/data /tmp/yolo-config
COPY access_control.py app.py camera_control.py camera_metrics.py dashboard.py far_tiles.py kitchen_profiles.py reporting.py uniforms.py gloves.py ./
COPY dashboard/ ./dashboard/
COPY models/kitchen-yoloe-expanded.pt models/kitchen-apron.pt models/yolo26n-pose.pt models/garment-prompts.npz models/glove-yolov8s.pt models/glove-LICENSE.txt ./models/
RUN python -m pip freeze --all > python-deps.txt \
    && (sha256sum *.py requirements.txt python-deps.txt; \
        find dashboard models -type f -print0 | sort -z | xargs -0 sha256sum) > release.sha256
ENV MPLCONFIGDIR=/tmp/yolo-config/matplotlib
USER ppe
EXPOSE 8765
ENTRYPOINT ["python", "dashboard.py", "--bind", "0.0.0.0"]
