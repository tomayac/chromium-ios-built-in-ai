/**
 * Copyright 2026 Google LLC
 * SPDX-License-Identifier: Apache-2.0
 */

import { defineConfig } from 'vite';
import { dirname, resolve } from 'path';
import { fileURLToPath } from 'url';

const __dirname = dirname(fileURLToPath(import.meta.url));
// A checkout of https://github.com/GoogleChromeLabs/web-ai-demos with the
// polyfills' `native` backend. Defaults to one next to this repository.
const webAIDemos = resolve(
  process.env.WEB_AI_DEMOS || resolve(__dirname, '../../web-ai-demos'),
);
const polyfill = resolve(webAIDemos, 'prompt-api-polyfill');
const taskPolyfills = resolve(webAIDemos, 'built-in-ai-task-apis-polyfills');

export default defineConfig({
  resolve: {
    alias: [
      {
        find: /^prompt-api-polyfill\/(.*)$/,
        replacement: `${polyfill}/$1`,
      },
      {
        find: /^prompt-api-polyfill$/,
        replacement: `${polyfill}/prompt-api-polyfill.js`,
      },
      {
        find: /^built-in-ai-task-apis-polyfills\/(.*)$/,
        replacement: `${taskPolyfills}/$1`,
      },
    ],
  },
  plugins: [
    {
      // The browser always provides the native bridge, so the SemanticEmbedder
      // polyfill never spawns its Transformers.js worker. Leave the worker out,
      // which would otherwise be built as a 70 MB asset.
      name: 'no-embedder-worker',
      enforce: 'pre',
      transform(code, id) {
        if (!id.endsWith('/semantic-embedder-api-polyfill.js')) {
          return null;
        }
        const spawn =
          /new Worker\(\s*new URL\('\.\/semantic-embedder-worker\.js', import\.meta\.url\),\s*\{ type: 'module' \},?\s*\)/;
        if (!spawn.test(code)) {
          this.error(
            'The SemanticEmbedder polyfill no longer spawns its worker as ' +
              'this plugin expects. Update the plugin.',
          );
        }
        return code.replace(
          spawn,
          "(() => { throw new DOMException('SemanticEmbedder needs the " +
            "browser\\'s native bridge.', 'NotSupportedError'); })()",
        );
      },
    },
    {
      name: 'native-backend-only',
      enforce: 'pre',
      resolveId(source, importer) {
        if (
          source === './backends-registry.js' &&
          importer?.startsWith(polyfill)
        ) {
          return resolve(__dirname, 'src/native-registry.js');
        }
        return null;
      },
    },
  ],
  build: {
    target: 'safari16',
    minify: true,
    outDir: 'dist',
    emptyOutDir: true,
    lib: {
      entry: resolve(__dirname, 'src/entry.js'),
      formats: ['iife'],
      name: 'BuiltInAINativeBundle',
      fileName: () => 'built-in-ai-native.js',
    },
    rollupOptions: {
      output: {
        // The built-in AI APIs exist in secure contexts only.
        banner: 'if (globalThis.isSecureContext) {',
        footer: '}',
      },
    },
  },
});
