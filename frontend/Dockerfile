FROM node:22-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build
FROM nginx:1.28-alpine
ENV NGINX_ENVSUBST_FILTER="^RAG_ANCHOR_GATEWAY_BODY_BYTES$"
COPY nginx.conf /etc/nginx/templates/default.conf.template
COPY --chmod=755 nginx-upload-limit.envsh /docker-entrypoint.d/15-rag-anchor-upload-limit.envsh
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 80
