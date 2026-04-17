.PHONY: check check-all clean

check:
	uv sync --group dev
	uv run python -m compileall src main.py
	uv run pytest -m "not slow and not gemini_live"

check-all:
	uv sync --group dev
	uv run python -m compileall src main.py
	uv run pytest

pub:
	zip -f -r pqr.zip report/ || echo no changes
	ssh simson.net mkdir simson.net/pqr
	scp pqr.zip simson.net:simson.net/pqr/pqr.zip
	scp -r report simson.net:simson.net/pqr/

clean:
	@set -e; \
	timestamp="$$(date +%Y-%m-%dT%H%M%S)"; \
	mkdir -p bak; \
	if [ -d downloads ]; then mv downloads "bak/$${timestamp}-downloads"; fi; \
	if [ -d output ]; then mv output "bak/$${timestamp}-output"; fi; \
	if [ -d report ]; then mv report "bak/$${timestamp}-report"; fi; \
	if [ -f data/chat_downloader.sqlite3 ]; then mv data/chat_downloader.sqlite3 "bak/$${timestamp}-chat_downloader.sqlite3"; fi
