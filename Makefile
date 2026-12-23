.PHONY: test selftest lint check build

RUFF ?= ruff

test:
	python3 -m unittest discover -s tests -v

selftest:
	python3 zyxel_gs1900.py selftest

lint:
	$(RUFF) check .
	$(RUFF) format --check .

check: lint test selftest

build:
	python3 -m build
