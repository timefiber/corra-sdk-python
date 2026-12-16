# Build the API reference: make html  ->  _build/html. Import it into tf-corra-docs with
#   scripts/import_reference.sh python latest <this repo>/docs/_build/html
PYTHON ?= python
html:
	$(PYTHON) gen_reference.py
	$(PYTHON) -m sphinx -b html -q -j 2 . _build/html
clean:
	rm -rf _build reference/services
