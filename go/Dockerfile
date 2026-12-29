# syntax=docker/dockerfile:1
FROM golang:1.24-bookworm AS builder

WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download

COPY . .
ARG TARGETOS=linux
ARG TARGETARCH=amd64
RUN CGO_ENABLED=0 GOOS=${TARGETOS} GOARCH=${TARGETARCH} \
    go build -trimpath -ldflags="-s -w" -o /out/fu ./cmd/fu

FROM scratch AS artifact
COPY --from=builder /out/fu /fu
ENTRYPOINT ["/fu"]
