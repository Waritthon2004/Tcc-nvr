# barcode-capture — frame-polling app: reads barcodes in a drawn area and files each as an event.
# Build context is the repository root (the SDK is copied from the checkout).
FROM python:3.11-slim AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# opencv-python-headless: no X/GL libraries needed in the container.
RUN pip install --no-cache-dir \
        "httpx>=0.27,<1.0" \
        "PyYAML>=6.0,<7.0" \
        "nats-py>=2.6" \
        "numpy>=1.26,<3" \
        "opencv-python-headless>=4.8,<6" \
        "zxing-cpp>=3.2,<4"

COPY sdk/opennvr-app-sdk /opt/opennvr-app-sdk
RUN pip install --no-cache-dir /opt/opennvr-app-sdk

COPY examples/barcode-capture/barcode_engine.py     ./
COPY examples/barcode-capture/barcode_capture.py    ./
COPY examples/barcode-capture/config.example.yml    ./config.example.yml
COPY examples/barcode-capture/config.docker.yml     ./config.docker.yml

ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "barcode_capture.py"]
CMD ["--config", "config.yml"]
