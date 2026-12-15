# syntax=docker/dockerfile:1.7
#
# Veritas Bill forensic workstation: Next.js 15 production image (Node 22 Alpine).
#
# Next.js resolves `rewrites()` at build time into .next/routes-manifest.json, so the API
# origin the `/api/*` proxy targets is a build argument. In docker-compose it is the `api`
# service on the internal network.

# ---------- deps: install the exact lockfile ----------
FROM node:22-alpine AS deps
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund

# ---------- builder: typecheck + production build ----------
FROM node:22-alpine AS builder
WORKDIR /app
ARG BACKEND_URL=http://api:8000
ENV BACKEND_URL=${BACKEND_URL} \
    NEXT_TELEMETRY_DISABLED=1
COPY --from=deps /app/node_modules ./node_modules
COPY . .
RUN npm run typecheck && npm run build

# ---------- runner: build output, non-root ----------
FROM node:22-alpine AS runner
WORKDIR /app
ARG BACKEND_URL=http://api:8000
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    BACKEND_URL=${BACKEND_URL}

# The full lockfile install, not --omit=dev: `next start` transpiles next.config.ts at boot
# and needs the `typescript` package to do it.
COPY package.json package-lock.json ./
COPY --from=deps /app/node_modules ./node_modules
COPY --from=builder --chown=node:node /app/.next ./.next
COPY --from=builder /app/next.config.ts ./next.config.ts

USER node
EXPOSE 3000
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
  CMD wget -q -O /dev/null http://127.0.0.1:3000/ || exit 1

CMD ["npm", "run", "start"]
