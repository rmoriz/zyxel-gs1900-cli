.PHONY: test selftest check build

test:
	python3 -m unittest discover -s tests -v

selftest:
	python3 zyxel_gs1900.py selftest

check: test selftest

build:
	python3 -m build
