FROM oven/bun:1
WORKDIR /app
COPY package.json bun.lock ./
RUN bun install --frozen-lockfile --production
COPY index.ts gen3_tracker.js gen3_onnx.js ./
COPY models ./models
ENV NODE_ENV=production
# the image's own unprivileged user: the service only reads its files, which stay owned by root
USER bun
CMD ["bun", "index.ts"]
