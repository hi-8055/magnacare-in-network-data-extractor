# MagnaCare data pipeline Makefile (works with GNU make on Windows and Unix)

.DEFAULT_GOAL := help
PYTHON ?= python

.PHONY: help install download extract scrub pipeline app all
.NOTPARALLEL: all

help:
	@echo MagnaCare PPO In-Network data pipeline
	@echo Usage: make [target] [PYTHON=path/to/python]
	@echo Targets:
	@echo   help      Show this help message [default]
	@echo   install   Install Python dependencies from requirements.txt
	@echo   download  Download raw MRF JSON to data/raw/MagnaCarePPO_In-Network.json
	@echo   extract   Export raw MRF JSON to output/magnacare_raw.xlsx
	@echo   scrub     Export scrubbed MRF JSON to output/magnacare_scrubbed.xlsx
	@echo   pipeline  Load cleaned data into data/processed/magnacare.db
	@echo   app       Run the Streamlit viewer (streamlit run app.py)
	@echo   all       Run download, extract, pipeline in that order

install:
	$(PYTHON) -m pip install -r requirements.txt

download:
	$(PYTHON) scripts/download.py

extract:
	$(PYTHON) scripts/json_to_excel.py

scrub:
	$(PYTHON) scripts/scrub_to_excel.py

pipeline:
	$(PYTHON) scripts/load_standard.py

app:
	$(PYTHON) -m streamlit run app.py

all: download extract pipeline
