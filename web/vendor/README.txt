@vercel/blob 3.0.1 browser client (Apache-2.0), bundled with:
  echo 'export { upload, uploadPresigned } from "@vercel/blob/client";' > entry.js && npx esbuild entry.js --bundle --format=esm --platform=browser --minify --outfile=web/vendor/blob-client.js
