/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  output: 'standalone',
  // Test instance uses an isolated build directory so it can run alongside
  // the default development server without touching frontend/.next.
  distDir: process.env.NEXT_DIST_DIR || '.next',
  async redirects() {
    return process.env.NEXT_PUBLIC_DESIGN_VIEWER === 'true'
      ? [{ source: '/', destination: '/detail-catalog', permanent: false }]
      : []
  },
  transpilePackages: ['@radix-ui/react-slot', '@radix-ui/react-dialog', '@radix-ui/react-dropdown-menu', '@radix-ui/react-select', '@radix-ui/react-tabs', '@radix-ui/react-toast', '@radix-ui/react-progress'],
}

module.exports = nextConfig
