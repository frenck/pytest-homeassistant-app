FROM python:3.15-alpine

RUN pip install --no-cache-dir aiohttp==3.14.5
RUN pip install --no-cache-dir probatio==0.13.0
COPY pytest_homeassistant_app /pytest_homeassistant_app/

CMD ["python3", "-u", "-m", "pytest_homeassistant_app.simulated.server"]
