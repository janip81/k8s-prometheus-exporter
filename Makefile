IMAGE_TAG=latest
REGISTRY=ghcr.io/janip81
IMAGE=$(REGISTRY)/k8s-prometheus-exporter:$(IMAGE_TAG)

all: image

image:
	docker build -t $(IMAGE) ./
	docker push $(IMAGE)

push: image
