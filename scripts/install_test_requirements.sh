#!/bin/sh
# Install the integration's requirements, then the test ones constrained by
# the installed Home Assistant's package_constraints.txt, so pymodbus is the
# version that Home Assistant release pins.
set -e
python -m pip install -r requirements.txt
constraints=$(python -c 'import importlib.util, pathlib; print(pathlib.Path(importlib.util.find_spec("homeassistant").origin).with_name("package_constraints.txt"))')
python -m pip install -r requirements_test.txt -c "$constraints"
