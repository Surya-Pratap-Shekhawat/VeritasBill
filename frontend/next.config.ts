import type { NextConfig } from "next";

const BACKEND_URL = (process.env.BACKEND_URL || "http://127.0.0.1:8000").replace(/\/+$/, "");

const nextConfig: NextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  // No floating dev-mode badge: it overlapped the case sidebar legend.
  devIndicators: false,
  // Proxied Server-Sent Events must reach the browser frame by frame; response compression
  // would buffer them. (The API client still falls back to polling if a stream stalls.)
  compress: false,
  async rewrites() {
    return [
      {
        source: "/api/:path*",
        destination: `${BACKEND_URL}/api/:path*`,
      },
    ];
  },
};

export default nextConfig;
