.PHONY: test test-python test-node test-install lint typecheck helm-lint docker-build

PYTHON ?= python3

test: lint test-python test-node test-install helm-lint

test-python:
	$(PYTHON) -m unittest discover -s adapter -p 'test_*.py' -v
	$(PYTHON) -m unittest -v plugins/hermes/test_plugin.py
	$(PYTHON) tests/acceptance/test_claude_code_live_smoke.py -v
	$(PYTHON) tests/acceptance/test_verify_feature_clients.py -v
	$(PYTHON) tests/test_trusted_execution.py

lint:
	ruff check adapter plugins/hermes examples/trusted-execution/tasks scripts/verify_receipt.py tests/test_trusted_execution.py tests/acceptance/claude_code_live_smoke.py tests/acceptance/test_claude_code_live_smoke.py tests/acceptance/trusted_tasks_acceptance.py tests/acceptance/merge_client_results.py tests/acceptance/cubesandbox_v071_volume_snapshot.py tests/acceptance/cubesandbox_v080_adapter_live.py tests/acceptance/cubesandbox_v090_adapter_live.py tests/acceptance/cubesandbox_release_smoke.py tests/acceptance/cubesandbox_mcp_gateway_smoke.py tests/acceptance/mcp_echo_server.py tests/acceptance/multi_backend_live.py tests/acceptance/openclaw_preset_live.py tests/acceptance/verify_feature_clients.py tests/acceptance/test_verify_feature_clients.py tests/acceptance/remote_mcp_live.py tests/acceptance/opensandbox_probe.py
	node --check plugins/openclaw/index.js
	node --check plugins/dsh/index.js
	node --check scripts/configure-opencode.mjs
	node --check tests/acceptance/opencode_live_smoke.mjs
	bash -n scripts/install.sh scripts/dev-up.sh

typecheck:
	mypy adapter plugins/hermes

test-node:
	node --check plugins/openclaw/index.js
	node --check plugins/dsh/index.js
	node --loader ./plugins/openclaw/test-loader.mjs plugins/openclaw/test-plugin.mjs
	node plugins/dsh/test-plugin.mjs

test-install:
	bash tests/test_install.sh

helm-lint:
	helm lint charts/cubesandbox-agent-adapter
	helm template test charts/cubesandbox-agent-adapter >/dev/null

docker-build:
	docker build -t cubesandbox-agent-adapter:dev adapter
