FROM python:3.12-slim
RUN pip install --no-cache-dir requests cryptography pyyaml openpyxl reportlab tzdata \
 && useradd -r -u 10001 collector \
 && mkdir /data && chown collector /data
WORKDIR /app
COPY collector.py sync_hosts.py report.py .
USER collector
HEALTHCHECK --interval=60s --timeout=5s --start-period=90s --retries=3 \
  CMD python -c "import os,time,sys; sys.exit(0 if time.time()-os.path.getmtime('/tmp/dss_last_ok')<300 else 1)"
CMD ["python", "-u", "collector.py"]
