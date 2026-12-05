# Caddy with this deployment's config baked in: the image is built wherever the
# Docker host is, so a bind-mounted file from this checkout would not exist there.
FROM caddy:2-alpine
COPY Caddyfile /etc/caddy/Caddyfile
