# Multi-stage Dockerfile for Hysteria95-NAS (FROM scratch, offline .srs + CA certs, slim sing-box)
ARG GO_IMAGE=golang:alpine
FROM ${GO_IMAGE} AS builder

ARG HTTP_PROXY=""
ARG HTTPS_PROXY=""
ARG SINGBOX_VERSION=""

ENV HTTP_PROXY=${HTTP_PROXY}
ENV HTTPS_PROXY=${HTTPS_PROXY}
ENV http_proxy=${HTTP_PROXY}
ENV https_proxy=${HTTPS_PROXY}
ENV GOPROXY=https://proxy.golang.org,direct

RUN apk add --no-cache curl tar ca-certificates jq || \
    (sed -i 's/dl-cdn.alpinelinux.org/mirrors.aliyun.com/g' /etc/apk/repositories && \
     env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy apk add --no-cache curl tar ca-certificates jq)

WORKDIR /build
COPY main.go index.html /build/

# Compile Go control panel (pure stdlib, zero external Go modules)
RUN ARCH="$(uname -m)"; \
    case "$ARCH" in \
      x86_64|amd64) GOARCH_VAL=amd64 ;; \
      aarch64|arm64) GOARCH_VAL=arm64 ;; \
      *) GOARCH_VAL=amd64 ;; \
    esac; \
    printf 'module hysteria95-nas\n\ngo 1.22\n' > go.mod && \
    CGO_ENABLED=0 GOOS=linux GOARCH="${GOARCH_VAL}" go build -trimpath -ldflags "-s -w" -o /out/hysteria95-nas .

# Fetch latest (or pinned) sing-box tag via proxy and slim-compile with required tags
RUN ARCH="$(uname -m)"; \
    case "$ARCH" in \
      x86_64|amd64) GOARCH_VAL=amd64 ;; \
      aarch64|arm64) GOARCH_VAL=arm64 ;; \
      *) GOARCH_VAL=amd64 ;; \
    esac; \
    mkdir -p /out/rules /sb_src && \
    TAG="${SINGBOX_VERSION}"; \
    if [ -z "$TAG" ]; then \
      TAG="$(curl -fsSL "https://api.github.com/repos/SagerNet/sing-box/releases/latest" 2>/dev/null | jq -r '.tag_name // empty' || true)"; \
    fi; \
    if [ -z "$TAG" ] || [ "$TAG" = "null" ]; then \
      EFF_URL="$(curl -fsSLI -o /dev/null -w '%{url_effective}' "https://github.com/SagerNet/sing-box/releases/latest" || true)"; \
      TAG="${EFF_URL##*/}"; \
    fi; \
    if [ -z "$TAG" ] || [ "$TAG" = "null" ] || [ "$TAG" = "latest" ]; then \
      echo "Failed to resolve latest sing-box release tag" >&2; \
      exit 1; \
    fi; \
    VER="${TAG#v}"; \
    curl -fsSL "https://github.com/SagerNet/sing-box/archive/refs/tags/${TAG}.tar.gz" -o /tmp/sb.tar.gz && \
    tar -xzf /tmp/sb.tar.gz -C /sb_src --strip-components=1 && \
    cd /sb_src && \
    CGO_ENABLED=0 GOOS=linux GOARCH="${GOARCH_VAL}" GOTOOLCHAIN=auto \
      go build -v -trimpath \
      -tags "with_gvisor,with_quic,with_clash_api" \
      -ldflags "-s -w -X github.com/sagernet/sing-box/constant.Version=${VER}" \
      -o /out/sing-box ./cmd/sing-box && \
    chmod +x /out/sing-box && \
    /out/sing-box version

# Pre-package offline .srs rule-sets so FROM scratch has zero external rule-download dependency
RUN curl -fsSL "https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set/geosite-cn.srs" -o /out/rules/geosite-cn.srs && \
    curl -fsSL "https://raw.githubusercontent.com/SagerNet/sing-geoip/rule-set/geoip-cn.srs" -o /out/rules/geoip-cn.srs && \
    curl -fsSL "https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set/geosite-category-ads-all.srs" -o /out/rules/geosite-ads.srs

FROM scratch
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
COPY --from=builder /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=builder /out/hysteria95-nas /app/hysteria95-nas
COPY --from=builder /out/sing-box /app/sing-box
COPY --from=builder /out/rules /app/rules
EXPOSE 9595 2080 53 9090
ENTRYPOINT ["/app/hysteria95-nas"]
