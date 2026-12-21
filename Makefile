.PHONY: run build stop logs

# Build the image and run the app in the foreground (Ctrl+C to stop).
run:
	docker compose up --build

# Build the image without running it.
build:
	docker compose build

# Stop and remove the container.
stop:
	docker compose down

# Tail logs from a running container.
logs:
	docker compose logs -f
