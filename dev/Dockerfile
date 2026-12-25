# Odoo's own image with what its browser tests and its linter need.
ARG VERSION=19.0
FROM odoo:${VERSION}
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3-websocket fonts-liberation fonts-noto-color-emoji libnss3 libatk1.0-0t64 \
      libatk-bridge2.0-0t64 libcups2t64 libxcomposite1 libxdamage1 libxfixes3 \
      libxrandr2 libgbm1 libasound2t64 libpango-1.0-0 libcairo2 libxkbcommon0 \
      python3-reportlab python3-pil \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s /chrome/chrome /usr/local/bin/chromium
USER odoo
