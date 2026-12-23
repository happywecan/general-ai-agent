# syntax=docker/dockerfile:1
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends fonts-noto-cjk && rm -rf /var/lib/apt/lists/*
RUN --mount=type=cache,target=/root/.cache/pip pip install numpy pandas matplotlib pillow sympy openpyxl pypdf python-docx trafilatura
ENV MATPLOTLIBRC=/etc/matplotlibrc MPLCONFIGDIR=/tmp/mpl MPLBACKEND=Agg PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
COPY matplotlibrc /etc/matplotlibrc
COPY runner.py /runner.py
USER 65534:65534
WORKDIR /work
ENTRYPOINT ["python", "-I", "/runner.py"]
