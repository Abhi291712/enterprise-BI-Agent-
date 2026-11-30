# Build the static UI, then serve it from nginx, which also reverse-proxies the API and the
# demo login so the browser talks to ONE origin (no CORS, no token-bearing cross-origin calls).
FROM node:22-alpine AS build
WORKDIR /ui
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY . .
RUN npm run build

FROM nginx:1.27-alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /ui/dist /usr/share/nginx/html
EXPOSE 8080
HEALTHCHECK --interval=10s --retries=10 CMD wget -qO- http://127.0.0.1:8080/ui-health || exit 1
