# Weigh bar stream decoder. Standard library only, so nothing to pip install.
FROM python:3.12-slim

WORKDIR /app
COPY decoder.py test_decoder.py capture.bin ./

# Default: decode the bundled capture. The CSV and log stay inside the container
# unless you mount a folder and point the output there (see README).
ENTRYPOINT ["python", "decoder.py"]
CMD ["capture.bin"]
