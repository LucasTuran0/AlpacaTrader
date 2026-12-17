FROM node:20-slim AS builder
WORKDIR /app
ARG VITE_BACKEND_URL
ARG VITE_WS_URL
ENV VITE_BACKEND_URL=$VITE_BACKEND_URL
ENV VITE_WS_URL=$VITE_WS_URL
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ .
RUN npm run build

FROM caddy:2-alpine
COPY --from=builder /app/dist /srv
COPY frontend/Caddyfile /etc/caddy/Caddyfile
