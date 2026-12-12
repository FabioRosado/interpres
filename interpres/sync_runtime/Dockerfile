FROM node:22-alpine

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts
COPY server.mjs ./

ENV PORT=3030
ENV DATA_DIR=/data
EXPOSE 3030
CMD ["node", "server.mjs"]
